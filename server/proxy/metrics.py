"""KeyRelay 輕量 Metrics（C1 — in-memory，唔落碟）。

安全不變式（守則 #4）：唔收 secret / prompt / response / completion。
只收 metadata：key_id / key_name / provider / status / duration_ms / tokens。
- Counter 走針風險：accept（百次級唔會爆炸）
- Latency histogram：固定 bucket boundaries（50/100/250/500/1000/2500/5000ms）
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Any


class RequestMetrics:
    """In-memory metrics collector，thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reset()

    # ── private ──────────────────────────────────────────────────────────────

    def _reset(self) -> None:
        self.total_requests: int = 0
        self.success_count: int = 0
        self.failure_count: int = 0
        # failure breakdown：category（rate_limit / auth_error / transport / ...）
        self.failures_by_category: dict[str, int] = defaultdict(int)
        # token 計數（只計有提供 usage 嘅回應）
        self.total_prompt_tokens: int = 0
        self.total_completion_tokens: int = 0
        self.total_tokens: int = 0
        self.requests_with_tokens: int = 0
        # 成本累計（USD，估算值，嚟自 router.pricing_for）
        self.total_cost_usd: float = 0.0
        # latency histogram（毫秒）
        self._latencies: list[float] = []
        # per-key：key_id → {requests/success/fail/tokens/cost_usd/provider/prompt/completion/rwt}
        self.by_key: dict[int, dict[str, Any]] = defaultdict(
            lambda: {
                "requests": 0, "success": 0, "failures": 0, "total_tokens": 0,
                "cost_usd": 0.0, "provider": "", "prompt_tokens": 0,
                "completion_tokens": 0, "requests_with_tokens": 0,
            }
        )
        # per-provider：provider → {requests/success/fail/tokens/cost_usd}
        self.by_provider: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"requests": 0, "success": 0, "failures": 0, "total_tokens": 0, "cost_usd": 0.0}
        )

    # ── public API ────────────────────────────────────────────────────────────

    def record(
        self,
        *,
        key_id: int,
        key_name: str,
        provider: str,
        status: int | None,
        duration_ms: float,
        tokens: dict | None = None,
        failure_category: str | None = None,
        cost_usd: float = 0.0,
    ) -> None:
        """記一條 completed request。streaming 喺收尾時抽 final usage 計 cost（同 non-stream 一致）。"""
        with self._lock:
            self.total_requests += 1
            is_success = status is not None and 200 <= status < 300
            if is_success:
                self.success_count += 1
            else:
                self.failure_count += 1
                cat = failure_category or "unknown"
                self.failures_by_category[cat] += 1

            if tokens:
                pt = tokens.get("prompt_tokens") or 0
                ct = tokens.get("completion_tokens") or 0
                tot = tokens.get("total_tokens") or (pt + ct)
                self.total_prompt_tokens += pt
                self.total_completion_tokens += ct
                self.total_tokens += tot
                self.requests_with_tokens += 1

            if cost_usd:
                self.total_cost_usd += cost_usd

            self._latencies.append(duration_ms)

            kd = self.by_key[key_id]
            kd["requests"] += 1
            kd["name"] = key_name
            kd["provider"] = provider
            if is_success:
                kd["success"] += 1
            else:
                kd["failures"] += 1
            if tokens:
                kd["total_tokens"] += tokens.get("total_tokens") or (
                    (tokens.get("prompt_tokens") or 0) + (tokens.get("completion_tokens") or 0)
                )
                kd["prompt_tokens"] = kd.get("prompt_tokens", 0) + (tokens.get("prompt_tokens") or 0)
                kd["completion_tokens"] = kd.get("completion_tokens", 0) + (tokens.get("completion_tokens") or 0)
                kd["requests_with_tokens"] = kd.get("requests_with_tokens", 0) + 1
            if cost_usd:
                kd["cost_usd"] += cost_usd

            pd = self.by_provider[provider]
            pd["requests"] += 1
            if is_success:
                pd["success"] += 1
            else:
                pd["failures"] += 1
            if tokens:
                pd["total_tokens"] += tokens.get("total_tokens") or (
                    (tokens.get("prompt_tokens") or 0) + (tokens.get("completion_tokens") or 0)
                )
            if cost_usd:
                pd["cost_usd"] += cost_usd

    def snapshot(self) -> dict[str, Any]:
        """返一個 snap（copy），唔阻塞 callers。"""
        with self._lock:
            latencies = list(self._latencies)

        buckets = [0, 0, 0, 0, 0, 0, 0]
        boundaries = [50, 100, 250, 500, 1000, 2500, float("inf")]
        for ms in latencies:
            for i, bound in enumerate(boundaries):
                if ms <= bound:
                    buckets[i] += 1
                    break

        avg_ms = (sum(latencies) / len(latencies)) if latencies else 0.0
        p50 = _percentile(latencies, 50)
        p95 = _percentile(latencies, 95)
        p99 = _percentile(latencies, 99)

        with self._lock:
            return {
                "total_requests": self.total_requests,
                "success_count": self.success_count,
                "failure_count": self.failure_count,
                "success_rate": (
                    round(self.success_count / self.total_requests, 4)
                    if self.total_requests
                    else 0.0
                ),
                "failures_by_category": dict(self.failures_by_category),
                "tokens": {
                    "prompt": self.total_prompt_tokens,
                    "completion": self.total_completion_tokens,
                    "total": self.total_tokens,
                    "requests_with_tokens": self.requests_with_tokens,
                },
                "cost_usd": round(self.total_cost_usd, 6),
                "latency_ms": {
                    "avg": round(avg_ms, 2),
                    "p50": round(p50, 2),
                    "p95": round(p95, 2),
                    "p99": round(p99, 2),
                    "histogram": {
                        "<=50ms": buckets[0],
                        "50-100ms": buckets[1],
                        "100-250ms": buckets[2],
                        "250-500ms": buckets[3],
                        "500-1000ms": buckets[4],
                        "1000-2500ms": buckets[5],
                        ">2500ms": buckets[6],
                    },
                },
                "by_key": {
                    str(k): {
                        "name": v.get("name", ""),
                        "provider": v.get("provider", ""),
                        "requests": v["requests"],
                        "success": v["success"],
                        "failures": v["failures"],
                        "total_tokens": v["total_tokens"],
                        "prompt_tokens": v.get("prompt_tokens", 0),
                        "completion_tokens": v.get("completion_tokens", 0),
                        "requests_with_tokens": v.get("requests_with_tokens", 0),
                        "cost_usd": round(v["cost_usd"], 6),
                    }
                    for k, v in self.by_key.items()
                },
                "by_provider": {
                    p: {
                        **v,
                        "cost_usd": round(v["cost_usd"], 6),
                    }
                    for p, v in self.by_provider.items()
                },
            }

    def reset(self) -> None:
        """測試用：清空 metrics。"""
        with self._lock:
            self._reset()


def _percentile(data: list[float], p: float) -> float:
    if not data:
        return 0.0
    s = sorted(data)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = f + 1
    if c >= len(s):
        return s[f]
    return s[f] + (k - f) * (s[c] - s[f])


# module-level 單例（engine 用呢個）
metrics = RequestMetrics()

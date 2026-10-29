"""KeyPool — 並發安全、單份 runtime 表示（micro-contract #3）+ B1 Key Selection。

設計邊界（B1 Definition of DoD）：
- `select()` 只做「由 eligible keys 揀一個」，**完全唔處理 failure / retry / cooldown update / health update**。
- KeyPool 唔知道「點解 request 失敗」；RetryController（B2）唔知道 round-robin 點實作；
  Provider（adapter）唔知道有幾多條 key。三者邊界守死。
- eligibility filter：enabled 且 cooldown_until <= now。disabled / cooldown key **唔消耗** rotation slot。
- 所有策略都有 **deterministic tie-break**，方便寫 test。
- concurrency-safe：所有共享 mutable state（cursor / wwr / keys）喺 asyncio.Lock 下原子操作。

Key state（global, shared）vs Request retry state（local, B2）絕對唔可以共用 mutable field：
  KeyState      : enabled / cooldown_until / health / failure_count / success_count
  RequestRetry  : attempt / max_attempts / elapsed / stream_started / request_id   （B2 才出現，唔可以喺 Key 上加）
`select()` 唔會寫入以上任何一個 retry field。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from .. import config


class HealthState(Enum):
    """內部態用 enum，唔用 emoji。UI 才 map：HEALTHY→🟢 DEGRADED→🟡 RATE_LIMITED→🟠 DISABLED→🔴 UNKNOWN→⚪"""
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    RATE_LIMITED = "rate_limited"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


# UI mapping（emoji 只留 UI 層；內部永遠用 enum）
HEALTH_EMOJI = {
    HealthState.HEALTHY: "🟢",
    HealthState.DEGRADED: "🟡",
    HealthState.RATE_LIMITED: "🟠",
    HealthState.DISABLED: "🔴",
    HealthState.UNKNOWN: "⚪",
}


class SelectionPolicy(Enum):
    ROUND_ROBIN = "round_robin"
    FAILOVER = "failover"
    WEIGHTED = "weighted"
    LEAST_FAILURE = "least_failure"
    FILL = "fill"           # 填滿優先：最空（success_count 最少）key 優先
    COST = "cost"          # 成本優先（舊預設；由 Router 保留 cost 排序處理）

    @classmethod
    def from_str(cls, s: str | None) -> "SelectionPolicy":
        try:
            return cls(s)
        except ValueError:
            return cls.ROUND_ROBIN

    @classmethod
    def all_values(cls) -> list[str]:
        return [p.value for p in cls]


@dataclass
class Key:
    id: int
    name: str
    provider: str
    secret: str                                   # plaintext，memory only
    models: list = field(default_factory=list)
    enabled: bool = True
    # ---- Key state（global, shared，由 KeyPool 管理）----
    priority: int = 0                             # failover: 數值細 = 首選（rank）
    weight: int = 1                               # weighted: smooth WRR 用
    cooldown_until: float = 0.0                   # epoch 秒；0 = 唔喺 cooldown
    cooldown_reason: Optional[str] = None         # "rate_limited" 等（observability / B5）
    last_error: Optional[str] = None              # 最近一次失敗原因（observability）
    last_error_at: Optional[float] = None         # 最近一次失敗時間
    failure_count: int = 0
    success_count: int = 0
    # ---- 排程探活（Phase 2：30s scheduler 寫，唔係 traffic）----
    last_probe_at: float = 0.0                   # epoch 秒，上次探活時間
    last_probe_ok: Optional[bool] = None         # None=未探過 / True=reachable / False=dead
    # ---- Phase 5：自動簽到（check-in）狀態 -----
    last_checkin_at: float = 0.0                 # epoch 秒，上次 check-in 時間
    checkin_miss_count: int = 0                  # 連續 Miss check-in 計數
    # ---- Phase 6：警報去重 -----
    notified_threshold: bool = False              # 是否已觸發過閾值警報
    # ---- Phase 2.5-ext：endpoint discovery + pricing ----
    endpoint_base_url: str = ""
    endpoint_kind: str = ""                      # openai / anthropic / google / custom（discover 結果）
    provider_label: str = ""                     # UI friendly name (e.g. "NVIDIA NIM")

    # ---------------- derived health（唔 stored，避免 cooldown 過期後 stale）----------------
    def in_cooldown(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.cooldown_until > 0 and self.cooldown_until > now

    def is_disabled(self) -> bool:
        return not self.enabled

    def health_state(self, now: float | None = None) -> HealthState:
        now = time.time() if now is None else now
        if self.is_disabled():
            return HealthState.DISABLED
        if self.in_cooldown(now):
            return HealthState.RATE_LIMITED
        if self.success_count == 0 and self.failure_count == 0:
            return HealthState.UNKNOWN
        if self.failure_count > 0:
            return HealthState.DEGRADED
        return HealthState.HEALTHY

    def to_health_dict(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        return {
            "key_id": self.id,
            "name": self.name,
            "provider": self.provider,
            "enabled": self.enabled,
            "priority": self.priority,
            "weight": self.weight,
            "health": self.health_state(now).value,
            "in_cooldown": self.in_cooldown(now),
            "cooldown_until": self.cooldown_until,
            "cooldown_reason": self.cooldown_reason,
            "failure_count": self.failure_count,
            "success_count": self.success_count,
            "last_error": self.last_error,
            "last_probe_at": self.last_probe_at,
            "last_probe_ok": self.last_probe_ok,
            # Phase 2.5-ext：endpoint discovery（畀 dashboard UI 用）
            "endpoint_base_url": self.endpoint_base_url,
            "endpoint_kind": self.endpoint_kind,
            "provider_label": self.provider_label,
        }


@dataclass
class SelectionResult:
    key_id: int
    provider: str
    selection_strategy: SelectionPolicy
    selection_reason: str
    key: Key                                       # memory-only 引用，唔序列化落 log/API


class KeyPool:
    def __init__(self):
        self._keys: list[Key] = []
        self._cursor = 0
        self._wwr: dict[int, int] = {}             # weighted smooth-RR 當前權重（KeyPool 內部態，唔喺 Key 上）
        self._lock = None
        self._lock_loop = None

    def _ensure_lock(self):
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    # ---------------- 載入 / 清除 ----------------
    def load(self, keys: list[dict]):
        """由解密後嘅 dict 列表載入（取代舊有內容）。DB 暫未存 priority/weight，缺省 0/1。"""
        self._keys = [
            Key(
                id=k["id"], name=k["name"], provider=k.get("provider") or "openai",
                secret=k["secret"], models=k.get("models") or [],
                enabled=k.get("enabled", True),
                priority=k.get("priority", 0),
                weight=k.get("weight", 1),
                cooldown_until=k.get("cooldown_until", 0.0),
                # health 係 derived（見 Key.health_state），唔 stored
                failure_count=k.get("failure_count", 0),
                success_count=k.get("success_count", 0),
                # Phase 2.5-ext：endpoint discovery fields
                endpoint_base_url=k.get("endpoint_base_url", ""),
                endpoint_kind=k.get("endpoint_kind", ""),
                provider_label=k.get("provider_label", ""),
            )
            for k in keys
        ]
        self._cursor = 0
        self._wwr = {}

    def clear(self):
        """lock 時調用：丟晒明文引用，令可 GC（micro-contract #3）。"""
        self._keys = []
        self._cursor = 0
        self._wwr = {}

    def is_empty(self) -> bool:
        return len(self._keys) == 0

    # ---------------- selection（B1 核心）----------------
    def select_sync(self, policy: SelectionPolicy = SelectionPolicy.ROUND_ROBIN,
                    provider: str | None = None,
                    model: str | None = None) -> SelectionResult | None:
        """同步揀一個 eligible key（無鎖、無 await → event-loop 單線程下原子執行）。
        Router 同步決策用呢個；legacy / 並發路徑用 async select()。"""
        now = time.time()
        eligible = [
            k for k in self._keys
            if (provider is None or k.provider == provider)
            and k.enabled
            and k.cooldown_until <= now
            and (model is None or "auto" in (k.models or []) or model in (k.models or []))
        ]
        if not eligible:
            return None

        if policy == SelectionPolicy.ROUND_ROBIN:
            k = eligible[self._cursor % len(eligible)]
            self._cursor = (self._cursor + 1) % len(eligible)
            reason = "round_robin"

        elif policy == SelectionPolicy.FAILOVER:
            # 「首選」（priority 數值最細）eligible key；唔 rotation，
            # A→B→C 嘅 progression 由 B2 RetryController 喺 key 失敗時發生。
            k = sorted(eligible, key=lambda x: (x.priority, x.id))[0]
            reason = "priority"

        elif policy == SelectionPolicy.WEIGHTED:
            # smooth weighted round-robin（Nginx 式），deterministic，唔用 random。
            k = self._weighted_pick(eligible)
            reason = "weighted"

        elif policy == SelectionPolicy.LEAST_FAILURE:
            # tie-break: failure_count ASC → priority DESC → key_id ASC
            k = sorted(eligible, key=lambda x: (x.failure_count, -x.priority, x.id))[0]
            reason = "least_failure"

        elif policy == SelectionPolicy.FILL:
            # 填滿優先：先用最空（success_count 最少）嘅 key，令各 key 均衡用盡配額；
            # tie-break: priority ASC → id ASC
            k = sorted(eligible, key=lambda x: (x.success_count, x.priority, x.id))[0]
            reason = "fill"

        else:  # pragma: no cover
            raise ValueError(f"unknown policy {policy}")

        return SelectionResult(
            key_id=k.id, provider=k.provider,
            selection_strategy=policy, selection_reason=reason, key=k,
        )

    async def select(self, policy: SelectionPolicy = SelectionPolicy.ROUND_ROBIN,
                     provider: str | None = None,
                     model: str | None = None) -> SelectionResult | None:
        """concurrency-safe 版（加鎖）。legacy engine branch 用。"""
        async with self._ensure_lock():
            return self.select_sync(policy, provider=provider, model=model)

    def _weighted_pick(self, eligible: list[Key]) -> Key:
        total = sum(k.weight for k in eligible)
        best: Key | None = None
        best_w = None
        for k in eligible:
            self._wwr[k.id] = self._wwr.get(k.id, 0) + k.weight
            if best is None or self._wwr[k.id] > best_w:
                best = k
                best_w = self._wwr[k.id]
        self._wwr[best.id] -= total
        return best

    # ---------------- A 兼容（round-robin default）----------------
    async def get_key(self, provider: str) -> Key | None:
        """Milestone A 路徑用：預設 round-robin，返回 Key 物件（含 secret）。"""
        res = await self.select(SelectionPolicy.ROUND_ROBIN, provider=provider)
        return res.key if res else None

    # ---------------- B2 全局 key state 變更（concurrency-safe）----------------
    # 呢啲方法只改 Key 嘅 global state（cooldown / enabled / health / counts），
    # **絕對唔會**寫任何 request retry field（attempt / request_id 等）。
    # 由 RetryController 在每次失敗後呼叫；Key state 可以被多 request 共享，但
    # request retry state 唔可以（invariant #2）。
    async def mark_cooldown(self, key_id: int, until_epoch: float, reason: str | None = None):
        async with self._ensure_lock():
            for k in self._keys:
                if k.id == key_id:
                    k.cooldown_until = until_epoch
                    k.cooldown_reason = reason
                    return

    async def mark_disabled(self, key_id: int, reason: str | None = None):
        async with self._ensure_lock():
            for k in self._keys:
                if k.id == key_id:
                    k.enabled = False
                    k.last_error = reason or "disabled"
                    k.last_error_at = time.time()
                    return

    async def record_success(self, key_id: int):
        async with self._ensure_lock():
            for k in self._keys:
                if k.id == key_id:
                    k.success_count += 1
                    k.failure_count = 0          # 成功後視為恢復 → HEALTHY（唔再 stored health）
                    k.last_error = None
                    k.last_error_at = None
                    return

    async def record_failure(self, key_id: int, error: str | None = None):
        async with self._ensure_lock():
            for k in self._keys:
                if k.id == key_id:
                    k.failure_count += 1
                    if error is not None:
                        k.last_error = str(error)[:200]
                        k.last_error_at = time.time()
                    return

    def count_by_provider(self) -> dict:
        out: dict[str, int] = {}
        for k in self._keys:
            out[k.provider] = out.get(k.provider, 0) + 1
        return out

    # ---------------- B3 Health snapshot（observability / B4 assertion）----------------
    def health_summary(self, now: float | None = None) -> list[dict]:
        return [k.to_health_dict(now) for k in self._keys]

    def health_by_id(self, now: float | None = None) -> dict:
        return {k.id: k.to_health_dict(now) for k in self._keys}

    # ---------------- Router support（Phase 2A）----------------
    def get_all_keys(self) -> list[Key]:
        """返回所有 key（包括 disabled/cooldown），供 Router 做進階 filtering。"""
        return list(self._keys)

    # ---------------- Phase 2：30s 排程探活 ----------------
    async def probe_all(self) -> dict:
        """主動探活：對每個有 secret + 已知 base url 嘅 key 做輕量 health_check。

        設計邊界：
        - 只寫 last_probe_at / last_probe_ok / last_error（探活態），**唔動** traffic 計數
          （success_count / failure_count 留畀真 request，避免污染 metrics）。
        - 無 key / 無 base url → 空操作（唔開 network client）。
        - 並發探活（asyncio.gather）+ 共用 trust_env=False client（避開 HTTP_PROXY）。
        - 單個 key 探活失敗唔影響其他 key；caller（scheduler）包整體 try。
        - 當 CHECKIN_ENABLED 開啟時，同步更新 last_checkin_at 並檢查 miss threshold。
        """
        from . import provider as P
        targets = [
            k for k in self._keys
            if k.secret and config.HEALTH_CHECK_BASE_URLS.get(k.provider)
        ]
        if not targets:
            return {"probed": 0, "ok": 0, "fail": 0}
        import httpx
        _shared = httpx.AsyncClient(timeout=8, verify=True, trust_env=False)
        async def _probe(k):
            # 用同一個 resolve_upstream_base（proxy path 嗰邊用嘅同一個正規化）——
            # 唔好探活打一個 URL、實際 request 打另一個（2026-10-29 實測過呢個坑：
            # endpoint 存成冇 /v1 → 探活打 /v1 見到 200 就當健康，proxy 打
            # SPA 頁面變 HTML → 502）。
            base = P.resolve_upstream_base(k.provider, k.endpoint_base_url)
            try:
                res = await P.get_adapter(k.provider).health_check(
                    k.secret, base, client=_shared)
                return k.id, res.get("status") == "healthy", res
            except Exception as e:  # 連唔到 / 異常 → dead
                return k.id, False, {"error": str(e)}
        try:
            out = await asyncio.gather(*[_probe(k) for k in targets])
        finally:
            await _shared.aclose()
        now = time.time()
        ok_n = fail_n = 0
        for kid, ok, res in out:
            k = next((x for x in self._keys if x.id == kid), None)
            if k is None:
                continue
            k.last_probe_at = now
            k.last_probe_ok = ok
            if ok:
                ok_n += 1
            else:
                fail_n += 1
                k.last_error = str(res.get("error") or res)[:200]
                k.last_error_at = now
            # Phase 5：check-in 更新（同步 last_checkin_at + miss 閾值檢查）
            if config.CHECKIN_ENABLED:
                if ok:
                    k.checkin_miss_count = 0
                    k.last_checkin_at = now
                else:
                    k.checkin_miss_count += 1
                    if k.checkin_miss_count >= config.KEY_CHECKIN_THRESHOLD:
                        # 超過閾值 → 標記離線 / cooldown
                        await POOL.mark_disabled(k.id, reason="checkin_miss_threshold")
                    k.last_checkin_at = now - config.CHECKIN_INTERVAL  # simulate missed
        return {"probed": len(targets), "ok": ok_n, "fail": fail_n}


def resolve_cooldown_seconds(retry_after: float | None, provider: str) -> float:
    """Cooldown 時長來源優先序（docs/04-proxy.md §3 / B3）：

        Retry-After header（Provider 已抽入 NormalizedError.retry_after）
          → provider-specific default（COOLDOWN_BY_PROVIDER）
          → 全局 default（PROXY_DEFAULT_COOLDOWN）

    唔解析 provider JSON；provider metadata 已經透過 NormalizedError 傳入。
    """
    if retry_after and retry_after > 0:
        return float(retry_after)
    return config.COOLDOWN_BY_PROVIDER.get(provider, config.PROXY_DEFAULT_COOLDOWN)

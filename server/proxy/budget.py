"""KeyRelay Budget Tracker（Phase 2C-2）— per-key 每日 cost 限額 + 超額 auto-disable。

設計：
- 限額喺 memory（restart 重置）；可日後落 DB。period 固定 "daily"（自然日重置）。
- 每次成功 request 扣 cost（嚟自 engine 嘅 estimate_cost）。
- 超額 → 返 (exceeded=True)，engine 負責 mark_disabled + log 警告（職責分離：tracker 只計數 + 判斷）。
- 安全：絕不存 secret / prompt / response；只存 key_id → 累計 cost + 限額。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Optional


class BudgetTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # key_id → {"limit": float, "spent": float, "day": str}
        self._budgets: dict[int, dict] = {}

    def set_budget(self, key_id: int, limit_usd: float) -> None:
        with self._lock:
            cur = self._budgets.get(key_id, {"spent": 0.0, "day": _today()})
            cur["limit"] = float(limit_usd)
            # 保留已花；如跨日則重置 spent
            if cur.get("day") != _today():
                cur["spent"] = 0.0
                cur["day"] = _today()
            self._budgets[key_id] = cur

    def clear_budget(self, key_id: int) -> None:
        with self._lock:
            self._budgets.pop(key_id, None)

    def charge(self, key_id: int, cost_usd: float) -> tuple[bool, float, float]:
        """扣 cost。返 (exceeded, spent, limit)。limit 未設 → 當無限額（exceeded=False）。"""
        if cost_usd <= 0:
            with self._lock:
                b = self._budgets.get(key_id)
                if b:
                    return (False, b["spent"], b.get("limit", 0.0))
                return (False, 0.0, 0.0)
        with self._lock:
            today = _today()
            b = self._budgets.get(key_id)
            if b is None:
                return (False, 0.0, 0.0)  # 無限額
            if b.get("day") != today:
                b["spent"] = 0.0
                b["day"] = today
            b["spent"] += cost_usd
            limit = b.get("limit", 0.0)
            exceeded = limit > 0 and b["spent"] >= limit
            return (exceeded, round(b["spent"], 6), limit)

    def state(self) -> list[dict]:
        with self._lock:
            out = []
            for kid, b in self._budgets.items():
                if b.get("day") != _today():
                    spent = 0.0
                else:
                    spent = b["spent"]
                out.append({
                    "key_id": kid,
                    "limit_usd": b.get("limit", 0.0),
                    "spent_usd": round(spent, 6),
                    "remaining_usd": round(max(0.0, b.get("limit", 0.0) - spent), 6),
                    "exceeded": b.get("limit", 0.0) > 0 and spent >= b.get("limit", 0.0),
                })
            return out


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# module-level 單例
tracker = BudgetTracker()

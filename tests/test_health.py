"""B3 — Health / Cooldown 測試。

重點：
- Health state 係 **derived**（由 enabled / cooldown_until / counts 計出），唔 stored，
  避免 cooldown 過期後 state stale。
- cooldown 由 429 觸發，唔當死 key（DISABLED vs RATE_LIMITED 分開）。
- resolve_cooldown_seconds：Retry-After → provider default → global default。
- health_summary() 俾 B4 壓測做斷言 / E2E 觀察用。
"""
import asyncio
import time

from server.proxy.keypool import (
    KeyPool,
    HealthState,
    resolve_cooldown_seconds,
)


def _pool(keys):
    p = KeyPool()
    p.load(keys)
    return p


# ---------------- derived health 狀態 ----------------
def test_health_unknown_initial():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    assert p._keys[0].health_state() == HealthState.UNKNOWN


def test_health_healthy_after_success():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    asyncio.run(p.record_success(1))
    assert p._keys[0].health_state() == HealthState.HEALTHY


def test_health_rate_limited_during_cooldown():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    asyncio.run(p.record_success(1))  # 先用過 → HEALTHY
    assert p._keys[0].health_state() == HealthState.HEALTHY
    asyncio.run(p.mark_cooldown(1, time.time() + 30, reason="rate_limited"))
    assert p._keys[0].health_state() == HealthState.RATE_LIMITED
    assert p._keys[0].in_cooldown()
    # 過期後 derived state 自動回到 HEALTHY（唔會 stale，唔使手動 reset）
    p._keys[0].cooldown_until = time.time() - 1
    assert p._keys[0].health_state() == HealthState.HEALTHY
    assert not p._keys[0].in_cooldown()


def test_health_disabled_not_stale():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    asyncio.run(p.record_success(1))
    asyncio.run(p.mark_disabled(1, reason="auth_error"))
    assert p._keys[0].health_state() == HealthState.DISABLED
    assert p._keys[0].is_disabled()


def test_health_degraded_then_healthy():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    asyncio.run(p.record_failure(1, error="500"))
    assert p._keys[0].health_state() == HealthState.DEGRADED
    asyncio.run(p.record_success(1))
    assert p._keys[0].health_state() == HealthState.HEALTHY
    assert p._keys[0].failure_count == 0  # 成功重置 failure → 唔再 DEGRADED


def test_cooldown_reason_recorded():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    asyncio.run(p.mark_cooldown(1, time.time() + 30, reason="rate_limited"))
    d = p._keys[0].to_health_dict()
    assert d["cooldown_reason"] == "rate_limited"
    assert d["last_error"] is None  # cooldown 唔寫 last_error（唔係 failure）


# ---------------- health snapshot（B4 斷言 / E2E 觀察）----------------
def test_health_summary_structure():
    p = _pool([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "k2", "provider": "anthropic", "secret": "s2"},
    ])
    asyncio.run(p.record_success(1))
    summary = p.health_summary()
    assert len(summary) == 2
    for d in summary:
        assert {"key_id", "name", "provider", "enabled", "health", "in_cooldown",
                "cooldown_until", "cooldown_reason", "failure_count",
                "success_count", "last_error"}.issubset(d.keys())
    assert summary[0]["health"] == "healthy"


def test_health_summary_reflects_cooldown():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    asyncio.run(p.mark_cooldown(1, time.time() + 30, reason="rate_limited"))
    d = p.health_summary()[0]
    assert d["health"] == "rate_limited"
    assert d["in_cooldown"] is True
    assert d["cooldown_reason"] == "rate_limited"


def test_health_by_id_lookup():
    p = _pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    by = p.health_by_id()
    assert 1 in by
    assert by[1]["provider"] == "openai"


# ---------------- cooldown 時長來源優先序 ----------------
def test_resolve_cooldown_priority():
    # Retry-After 勝出
    assert resolve_cooldown_seconds(120, "openai") == 120.0
    # 無 Retry-After → provider default（anthropic=90）
    assert resolve_cooldown_seconds(None, "anthropic") == 90.0
    # 無 Retry-After + 未知 provider → 全局 default（60）
    assert resolve_cooldown_seconds(None, "unknown") == 60.0
    # retry_after <= 0 當無效 → 用 default
    assert resolve_cooldown_seconds(0, "openai") == 60.0


# ---------------- B4 依賴：disabled key 唔會被 select 揀中 ----------------
def test_disabled_key_excluded_from_selection():
    p = _pool([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2"},
    ])
    asyncio.run(p.mark_disabled(1))
    sel = asyncio.run(p.select(provider="openai"))
    assert sel is not None
    assert sel.key_id == 2  # k1 disabled → 只可以揀 k2

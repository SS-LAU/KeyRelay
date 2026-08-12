"""Milestone B1 — Key Selection 測試。

只驗 selection；唔驗 failure/retry/cooldown update/health update（嗰啲係 B2/B3）。
所有策略 deterministic tie-break，方便重複驗證。
"""
import asyncio
import time

from server.proxy.keypool import (
    KeyPool,
    Key,
    SelectionPolicy,
    HealthState,
    SelectionResult,
)


def _pool(keys: list[dict]) -> KeyPool:
    p = KeyPool()
    p.load(keys)
    return p


def _sel(p: KeyPool, policy: SelectionPolicy, provider: str | None = "openai") -> SelectionResult:
    return asyncio.run(p.select(policy, provider=provider))


# ---------------- B1-1 round_robin ----------------
def test_round_robin():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2"},
        {"id": 3, "name": "c", "provider": "openai", "secret": "s3"},
    ])
    got = [_sel(p, SelectionPolicy.ROUND_ROBIN).key_id for _ in range(6)]
    assert got == [1, 2, 3, 1, 2, 3]


# ---------------- B1-2 failover（priority 細 = 首選，唔 rotation）----------------
def test_failover():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "priority": 10},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "priority": 20},
        {"id": 3, "name": "c", "provider": "openai", "secret": "s3", "priority": 30},
    ])
    first = _sel(p, SelectionPolicy.FAILOVER)
    second = _sel(p, SelectionPolicy.FAILOVER)
    # 每次 request 都由首選 key 開始；stateless
    assert first.key_id == 1 and first.selection_reason == "priority"
    assert second.key_id == 1


# ---------------- B1-3 weighted（smooth WRR，deterministic scheduling）----------------
def test_weighted():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "weight": 3},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "weight": 1},
    ])
    total = 3 + 1
    counts: dict[int, int] = {}
    for _ in range(total):
        r = _sel(p, SelectionPolicy.WEIGHTED)
        counts[r.key_id] = counts.get(r.key_id, 0) + 1
    # 一個完整 cycle 內，揀中次數 = weight（唔靠 random）
    assert counts == {1: 3, 2: 1}


# ---------------- B1-4 least_failure（failure ASC → priority DESC → id ASC）----------------
def test_least_failure():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "failure_count": 0, "priority": 10},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "failure_count": 0, "priority": 20},
        {"id": 3, "name": "c", "provider": "openai", "secret": "s3", "failure_count": 1, "priority": 30},
    ])
    r = _sel(p, SelectionPolicy.LEAST_FAILURE)
    # A/B 同 failure=0 → priority DESC → B(20) > A(10)
    assert r.key_id == 2 and r.selection_reason == "least_failure"


# ---------------- B1-5 disabled 唔入選 ----------------
def test_disabled_excluded():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "enabled": True},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "enabled": False},
    ])
    for _ in range(3):
        r = _sel(p, SelectionPolicy.ROUND_ROBIN)
        assert r.key_id == 1          # 永遠唔會揀到 disabled key


# ---------------- B1-6 cooldown 唔入選（亦唔消耗 rotation slot）----------------
def test_cooldown_excluded():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1",
         "cooldown_until": time.time() + 100},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2"},
    ])
    for _ in range(3):
        r = _sel(p, SelectionPolicy.ROUND_ROBIN)
        assert r.key_id == 2          # cooldown key 唔會被揀


# ---------------- B1-7 deterministic tie-break ----------------
def test_deterministic_tiebreak():
    # failover 同 priority → key_id ASC
    p1 = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "priority": 5},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "priority": 5},
    ])
    assert _sel(p1, SelectionPolicy.FAILOVER).key_id == 1

    # least_failure 同 failure/priority → key_id ASC
    p2 = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "failure_count": 0, "priority": 5},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "failure_count": 0, "priority": 5},
    ])
    assert _sel(p2, SelectionPolicy.LEAST_FAILURE).key_id == 1


# ---------------- B1-8 selection 唔可以 mutate retry state（invariant #2）----------------
def test_selection_does_not_mutate_retry_state():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1", "failure_count": 2},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2", "failure_count": 5},
    ])
    for _ in range(4):
        _sel(p, SelectionPolicy.ROUND_ROBIN)

    # Key 嘅 failure_count 唔應該被 selection 改到
    assert p._keys[0].failure_count == 2
    assert p._keys[1].failure_count == 5
    # Key 物件上絕對唔可以有 retry field
    for k in p._keys:
        assert not hasattr(k, "attempt")
        assert not hasattr(k, "retry_count")
        assert not hasattr(k, "max_attempts")
        assert not hasattr(k, "request_id")
    # SelectionResult 都唔可以帶 retry/request metadata
    fields = {f.name for f in SelectionResult.__dataclass_fields__.values()} \
        if hasattr(SelectionResult, "__dataclass_fields__") else set()
    assert "attempt" not in fields
    assert "request_id" not in fields


# ---------------- B1 concurrency-safe（輕量；完整 50-concurrent 留 B4）----------------
def test_concurrent_select_threadsafe():
    p = _pool([
        {"id": 1, "name": "a", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "b", "provider": "openai", "secret": "s2"},
    ])

    async def run():
        tasks = [p.select(SelectionPolicy.ROUND_ROBIN, provider="openai") for _ in range(20)]
        return await asyncio.gather(*tasks)

    results = asyncio.run(run())
    assert len(results) == 20
    for r in results:
        assert r is not None
        assert r.key_id in (1, 2)

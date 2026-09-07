"""Milestone B4 — 併發（Concurrency）測試。

B4 係純測試 gate：production code（KeyPool.select 嘅 asyncio.Lock、B3 derived health_state）
已經喺 B1/B3 就位，呢度驗證「把鎖真正有用」——50 同時 request 唔會 race 令某 key 被大量重複揀中，
而 cooldown 緊嘅 key 唔會被新 request 揀到。

守則（同 B1–B3 一致）：
- selection 同 failure/retry/cooldown 分離；呢度只驗 select() 嘅併發正確性 + cooldown 唔會被 race 漏睇。
- 斷言用 B3 嘅 Key.health_state()（derived，唔用 emoji）。
- 唔改任何 production 邏輯；純加測試。
"""
import asyncio
import time

import httpx
import pytest

from server import config, db
from server.proxy import engine
from server.proxy.keypool import KeyPool, SelectionPolicy


# 測試唔使退避，加速（同 test_retry.py）
@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_BASE", 0)


# ---------------- helpers ----------------
def _pool(keys: list[dict]) -> KeyPool:
    p = KeyPool()
    p.load(keys)
    return p


def _five_keys() -> list[dict]:
    return [
        {"id": i, "name": f"k{i}", "provider": "openai", "secret": f"s{i}"}
        for i in range(1, 6)
    ]


def _load_engine_pool(keys: list[dict]):
    p = KeyPool()
    p.load(keys)
    engine.POOL = p
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    db.set_proxy_token_hash("x")  # handle 唔查，但保險


def _latency_transport(calls: list, status_map: dict | None = None,
                       retry_after_map: dict | None = None, latency: float = 0.005):
    """async handler：記低用到邊條 key secret + 加少少 latency 令 request 真正併發交錯。"""
    status_map = status_map or {}
    retry_after_map = retry_after_map or {}

    async def handler(request):
        h = request.headers
        secret = ""
        if "authorization" in h:
            secret = h["authorization"].split(" ", 1)[1]
        elif "x-api-key" in h:
            secret = h["x-api-key"]
        calls.append(secret)
        await asyncio.sleep(latency)
        status = status_map.get(secret, 200)
        hdrs = {}
        if secret in retry_after_map:
            hdrs["Retry-After"] = str(retry_after_map[secret])
        if 200 <= status < 300:
            if request.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json={
                    "choices": [{"message": {"content": "ok"}}],
                    "model": "gpt-4o",
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}, headers=hdrs)
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={
                    "content": [{"type": "text", "text": "ok"}],
                    "model": "claude-x",
                    "usage": {"input_tokens": 1, "output_tokens": 1}}, headers=hdrs)
        return httpx.Response(status, json={"error": "boom"}, headers=hdrs)

    return handler


def _install(transport, monkeypatch):
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(
                            transport=httpx.MockTransport(transport), base_url="http://mock"))


# ---------------- B4-1：50 併發 select()，round-robin 精確 10/10/10/10/10 ----------------
def test_fifty_concurrent_selects_even_distribution():
    p = _pool(_five_keys())

    async def run():
        tasks = [p.select(SelectionPolicy.ROUND_ROBIN, provider="openai") for _ in range(50)]
        return await asyncio.gather(*tasks)

    results = asyncio.run(run())
    assert len(results) == 50
    counts = {}
    for r in results:
        counts[r.key_id] = counts.get(r.key_id, 0) + 1
    # 鎖定 cursor 下 50 次選擇必須精確 10/10/10/10/10；
    # 若 cursor 更新有 race（lost update），會變成某 key 被大量重複揀中。
    assert counts == {1: 10, 2: 10, 3: 10, 4: 10, 5: 10}


# ---------------- B4-2：key2 預先 cooldown + 50 併發 → 0 揀 key2 ----------------
def test_concurrent_select_excludes_pre_cooldown_key():
    now = time.time()
    keys = _five_keys()
    keys[1]["cooldown_until"] = now + 100     # key2 入 cooldown
    p = _pool(keys)

    async def run():
        tasks = [p.select(SelectionPolicy.ROUND_ROBIN, provider="openai") for _ in range(50)]
        return await asyncio.gather(*tasks)

    results = asyncio.run(run())
    for r in results:
        assert r.key_id != 2                  # cooldown key 永遠唔會被併發 select 揀到
    counts = {}
    for r in results:
        counts[r.key_id] = counts.get(r.key_id, 0) + 1
    # 剩低 4 個 eligible key（1,3,4,5）→ 50/4 = 13/13/12/12
    assert counts == {1: 13, 3: 13, 4: 12, 5: 12}


# ---------------- B4-3：先落 cooldown，再 50 併發「新 request」→ 全部 skip key2 ----------------
def test_concurrent_new_requests_skip_cooldown_key():
    p = _pool(_five_keys())

    async def run():
        # 先落 cooldown（模擬某 request 撞 429 後 engine 觸發）
        await p.mark_cooldown(2, time.time() + 100, reason="rate_limited")
        # 再 50 個全新併發 request
        tasks = [p.select(SelectionPolicy.ROUND_ROBIN, provider="openai") for _ in range(50)]
        return await asyncio.gather(*tasks)

    results = asyncio.run(run())
    for r in results:
        assert r.key_id != 2                  # 新 request 一律唔會揀 cooldown 緊嘅 key2
    # 斷言用 B3 derived health_state：key2 = RATE_LIMITED
    assert p._keys[1].health_state().value == "rate_limited"
    counts = {}
    for r in results:
        counts[r.key_id] = counts.get(r.key_id, 0) + 1
    assert counts == {1: 13, 3: 13, 4: 12, 5: 12}


# ---------------- B4-4：50 併發 engine.handle（全 200 + latency）→ 每 key 精確用 10 次 ----------------
def test_fifty_concurrent_handle_fairness(monkeypatch):
    _load_engine_pool(_five_keys())
    calls: list[str] = []
    _install(_latency_transport(calls), monkeypatch)

    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}

    async def run():
        return await asyncio.gather(*[engine.handle("openai", body) for _ in range(50)])

    results = asyncio.run(run())
    assert len(results) == 50
    # 每個 handle 都用咗某 key 一次；50 次 → 5 key 各 10（cursor 鎖定，整鏈併發安全）
    counts = {}
    for s in calls:
        counts[s] = counts.get(s, 0) + 1
    assert counts == {"s1": 10, "s2": 10, "s3": 10, "s4": 10, "s5": 10}


# ---------------- B4-5：真實 request 觸發 cooldown（wave1 key2→429），wave2 45 併發全 skip key2 ----------------
def test_concurrent_cooldown_set_by_request_then_respected(monkeypatch):
    _load_engine_pool(_five_keys())
    calls: list[str] = []
    # wave1：key2 → 429（帶 Retry-After）；其餘 200
    _install(_latency_transport(calls, status_map={"s2": 429},
                                retry_after_map={"s2": "30"}), monkeypatch)
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}

    async def run():
        # wave1：5 個併發 request，其中一條撞 key2→429 → key2 入 cooldown
        await asyncio.gather(*[engine.handle("openai", body) for _ in range(5)])
        # wave2：45 個全新併發 request（全部 200）→ 必須 skip cooldown 緊嘅 key2
        await asyncio.gather(*[engine.handle("openai", body) for _ in range(45)])

    asyncio.run(run())

    # wave1 令 key2 入咗 cooldown（B3 derived health）
    key2 = next(k for k in engine.POOL._keys if k.id == 2)
    assert key2.health_state().value == "rate_limited"
    assert key2.cooldown_until > time.time()

    # wave2 全部 call 嘅 secret 統計：key2（s2）必須 0 次
    # calls 含 wave1（含 1 次 s2 嘅 429）+ wave2；只驗 wave2 = 最後 45 個
    wave2 = calls[-45:]
    assert "s2" not in wave2
    # wave2 四條 key 大致均分（45/4 = 12/11/11/11 附近）
    w2_counts = {}
    for s in wave2:
        w2_counts[s] = w2_counts.get(s, 0) + 1
    assert set(w2_counts.keys()) == {"s1", "s3", "s4", "s5"}
    assert all(10 <= c <= 13 for c in w2_counts.values())

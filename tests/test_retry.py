"""Milestone B2 — Retry / Failover / Cooldown 測試。

守三條 architecture boundary（docs/02-architecture §10）：
  KeyPool.select()       唔知點解 request 失敗
  FailureClassifier      唔解析 provider JSON
  RetryController        唔知 round-robin 點做（只持 per-request budget）
"""
import asyncio
import time

import httpx
import pytest

from server import config, db
from server.proxy import engine, provider as P
from server.proxy.keypool import KeyPool


# 測試唔使退避，加速
@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_BASE", 0)


# ---------------- helpers ----------------
def _load_pool(keys: list[dict]):
    p = KeyPool()
    p.load(keys)
    engine.POOL = p
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    db.set_proxy_token_hash("x")  # proxy_ready True（handle 唔查，但保險）


def _status_transport(status_map: dict, retry_after_map: dict | None = None):
    calls = []
    def handler(request):
        calls.append(1)
        h = request.headers
        secret = ""
        if "authorization" in h:
            secret = h["authorization"].split(" ", 1)[1]
        elif "x-api-key" in h:
            secret = h["x-api-key"]
        status = status_map.get(secret, 200)
        hdrs = {}
        if retry_after_map and secret in retry_after_map:
            hdrs["Retry-After"] = str(retry_after_map[secret])
        if 200 <= status < 300:
            if request.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                                 "model": "gpt-4o",
                                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1}}, headers=hdrs)
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}],
                                                 "model": "claude-x",
                                                 "usage": {"input_tokens": 1, "output_tokens": 1}}, headers=hdrs)
        return httpx.Response(status, json={"error": "boom"}, headers=hdrs)
    return handler, calls


def _install(transport, monkeypatch):
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(transport), base_url="http://mock"))


# ---------------- FailureClassifier 簽名（canonical = 04-proxy §3）----------------
def test_classifier_signature():
    c = P.FailureClassifier()
    # status-only
    assert c.classify(200) == P.FailureAction.SUCCESS
    assert c.classify(401) == P.FailureAction.DISABLE
    assert c.classify(429) == P.FailureAction.COOLDOWN
    assert c.classify(400) == P.FailureAction.NO_FAILOVER
    assert c.classify(500) == P.FailureAction.RETRY
    # exception（network / timeout）→ RETRY，唔睇 status
    assert c.classify(None, None, httpx.ConnectError("x")) == P.FailureAction.RETRY
    # provider_error 優先於 status（429 帶 retry_after metadata）
    ne = P.NormalizedError(status=429, category="rate_limit", retry_after=42.0)
    assert c.classify(200, ne, None) == P.FailureAction.COOLDOWN


def test_normalized_error_retry_after_extracted():
    a = P.ADAPTERS["openai"]
    ne = a.normalize_error(429, "{}", headers={"Retry-After": "15"})
    assert ne.retry_after == 15.0
    assert a.normalize_error(429, "{}", headers={}).retry_after is None


# ---------------- RetryController 只持 per-request budget ----------------
def test_retry_controller_budget():
    c = engine.retry.RetryController("r1", max_attempts=3)
    assert c.can_attempt()
    c.register_attempt(); assert c.can_attempt()
    c.register_attempt(); assert c.can_attempt()
    c.register_attempt(); assert not c.can_attempt()
    assert not hasattr(c, "key")  # 唔知 key 嘢


# ---------------- B2 核心：per-request attempts == 3 ----------------
def test_per_request_attempts_equal_three(monkeypatch):
    _load_pool([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2"},
        {"id": 3, "name": "k3", "provider": "openai", "secret": "s3"},
    ])
    handler, calls = _status_transport({"s1": 500, "s2": 500, "s3": 200})
    _install(handler, monkeypatch)
    r = asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert r["choices"][0]["message"]["content"] == "ok"
    # attempt1 s1=500 → attempt2 s2=500 → attempt3 s3=200
    assert len(calls) == 3


# ---------------- budget 用晒就停，唔無限 loop ----------------
def test_single_key_retry_budget_three(monkeypatch):
    _load_pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    handler, calls = _status_transport({"s1": 500})
    _install(handler, monkeypatch)
    with pytest.raises(engine.ProxyError) as e:
        asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert e.value.status == 500
    assert len(calls) == config.PROXY_MAX_ATTEMPTS == 3


# ---------------- 429 → cooldown，無 eligible key → 停（唔 loop）----------------
def test_429_cooldown_no_infinite_loop(monkeypatch):
    _load_pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    handler, calls = _status_transport({"s1": 429}, retry_after_map={"s1": "30"})
    _install(handler, monkeypatch)
    with pytest.raises(engine.ProxyError) as e:
        asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert e.value.status == 429
    assert len(calls) == 1  # 429 → cooldown → 下一輪 select 無 eligible → 停
    assert engine.POOL._keys[0].cooldown_until > time.time()
    assert engine.POOL._keys[0].health_state().value == "rate_limited"


# ---------------- 401 → disable key ----------------
def test_disable_on_401(monkeypatch):
    _load_pool([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2"},
    ])
    handler, calls = _status_transport({"s1": 401, "s2": 200})
    _install(handler, monkeypatch)
    r = asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert r["choices"][0]["message"]["content"] == "ok"
    assert engine.POOL._keys[0].enabled is False
    assert engine.POOL._keys[0].health_state().value == "disabled"
    assert len(calls) == 2


# ---------------- 400 → 唔 failover（client error）----------------
def test_no_failover_on_400(monkeypatch):
    _load_pool([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2"},
    ])
    handler, calls = _status_transport({"s1": 400, "s2": 200})
    _install(handler, monkeypatch)
    with pytest.raises(engine.ProxyError) as e:
        asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert e.value.status == 400
    assert len(calls) == 1  # 連 k2 都唔會試


# ---------------- 成功只試一次 ----------------
def test_success_first_try_single_attempt(monkeypatch):
    _load_pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    handler, calls = _status_transport({"s1": 200})
    _install(handler, monkeypatch)
    r = asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert r["choices"][0]["message"]["content"] == "ok"
    assert len(calls) == 1


# ---------------- cross-key retry leak（Key state global / request retry local）----------------
def test_no_cross_key_retry_leak(monkeypatch):
    _load_pool([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1"},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2"},
    ])
    # Request A: k1 → 429（cooldown，global key state）→ failover → k2 → 200
    # Request B: 全新 RetryController，應揀到 k2（唔係 cooldown 緊嘅 k1）
    handler, calls = _status_transport({"s1": 429, "s2": 200}, retry_after_map={"s1": "30"})
    _install(handler, monkeypatch)
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    rA = asyncio.run(engine.handle("openai", body))
    assert rA["choices"][0]["message"]["content"] == "ok"
    assert engine.POOL._keys[0].cooldown_until > time.time()  # k1 入 cooldown（global，跨 request 共享）

    rB = asyncio.run(engine.handle("openai", body))
    assert rB["choices"][0]["message"]["content"] == "ok"
    # B 冇揀到 cooldown 緊嘅 k1：k1 success_count 仍然 0（k1 從未被 B 用）
    assert engine.POOL._keys[0].success_count == 0
    # request retry state 唔可以漏去 Key 物件（invariant #2）
    for k in engine.POOL._keys:
        assert not hasattr(k, "attempt")
        assert not hasattr(k, "request_id")


# ---------------- anthropic 路徑都過同一套 ----------------
def test_anthropic_429_cooldown(monkeypatch):
    _load_pool([{"id": 1, "name": "k1", "provider": "anthropic", "secret": "ant1"}])
    handler, calls = _status_transport({"ant1": 429}, retry_after_map={"ant1": "10"})
    _install(handler, monkeypatch)
    with pytest.raises(engine.ProxyError) as e:
        asyncio.run(engine.handle("anthropic",
                                  {"model": "claude-x", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}))
    assert e.value.status == 429
    assert engine.POOL._keys[0].cooldown_until > time.time()


# ---------------- integration：經 app + 真 proxy token ----------------
def test_integration_429_cooldown_via_app(client, monkeypatch):
    from test_proxy import _setup, _admin_headers, _add_key
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    # override transport：該 key secret = sk-openai-123 → 429
    handler, calls = _status_transport({"sk-openai-123": 429}, retry_after_map={"sk-openai-123": "30"})
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://mock"))
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": f"Bearer {s['proxy_token']}"})
    assert r.status_code == 429
    # key 入咗 cooldown（global state 由 engine 更新，唔係 route 層）
    for k in engine.POOL._keys:
        if k.secret == "sk-openai-123":
            assert k.cooldown_until > time.time()
            break
    else:
        pytest.fail("key 搵唔到")

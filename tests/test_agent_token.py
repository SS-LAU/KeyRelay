"""Phase 2 後段 per-agent token + X-KeyRelay-Agent 歸因測試。

重點：
- rotate：返 plaintext（64 hex）+ DB 只存 hash
- resolve：token → agent_id；錯 token → None
- revoke：清 hash + 清 in-memory map；status exists=false
- proxy_guard：per-agent token 收咗唔係 401；錯 token 係 401
- X-KeyRelay-Agent：上遊 request headers 注入 agent name，且強制 overwrite client 自帶值
"""
import asyncio
import httpx

from server import db
import server.main as _m
from server.proxy import engine as _engine
from server.proxy.router import RoutingDecision
from server.proxy.keypool import SelectionPolicy

ORIGIN = _m.config.EXPECTED_ORIGIN


def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], "Origin": ORIGIN}


def _clear_agents():
    with db._conn() as c:
        c.execute("DELETE FROM agents")


# ---------------- per-agent token 生命週期 ----------------

def test_rotate_returns_plaintext_stores_hash(client):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    aid = client.post("/api/agents", json={"name": "a1", "type": "custom"}, headers=h).json()["id"]
    rt = client.post(f"/api/agents/{aid}/token", headers=h)
    assert rt.status_code == 200
    tok = rt.json()["proxy_token"]
    assert len(tok) == 64  # 32-byte CSPRNG hex
    assert db.get_agent_token_hash(aid) is not None
    _clear_agents()


def test_resolve_maps_token_to_agent(client):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    aid = client.post("/api/agents", json={"name": "a1", "type": "custom"}, headers=h).json()["id"]
    tok = client.post(f"/api/agents/{aid}/token", headers=h).json()["proxy_token"]
    assert db.resolve_agent_token(tok) == aid
    assert db.resolve_agent_token("deadbeef" * 16) is None
    _clear_agents()


def test_revoke_clears_token(client):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    aid = client.post("/api/agents", json={"name": "a1", "type": "custom"}, headers=h).json()["id"]
    tok = client.post(f"/api/agents/{aid}/token", headers=h).json()["proxy_token"]
    assert db.get_agent_token_hash(aid) is not None
    d = client.delete(f"/api/agents/{aid}/token", headers=h)
    assert d.status_code == 200
    assert db.get_agent_token_hash(aid) is None
    assert db.resolve_agent_token(tok) is None
    st = client.get(f"/api/agents/{aid}/token/status", headers=h).json()
    assert st["exists"] is False
    _clear_agents()


def test_proxy_guard_accepts_per_agent_token(client):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    aid = client.post("/api/agents", json={"name": "a1", "type": "custom"}, headers=h).json()["id"]
    tok = client.post(f"/api/agents/{aid}/token", headers=h).json()["proxy_token"]
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    # 錯 token → 401
    r1 = client.post("/v1/chat/completions", json=body,
                     headers={"Authorization": f"Bearer WRONG{tok}"})
    assert r1.status_code == 401
    # per-agent token → 唔係 401（auth 收咗；503 都代表過咗 auth）
    r2 = client.post("/v1/chat/completions", json=body,
                     headers={"Authorization": f"Bearer {tok}"})
    assert r2.status_code != 401
    _clear_agents()


# ---------------- X-KeyRelay-Agent 注入 ----------------

class _CapClient:
    def __init__(self):
        self.calls = []
    async def post(self, path, headers=None, json=None, **kwargs):
        self.calls.append({"headers": dict(headers or {})})
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "object": "chat.completion", "model": "gpt-4o",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
    async def aclose(self):
        pass


class _StubKey:
    def __init__(self, id=1, name="k", secret="sk-x", provider="openai"):
        self.id = id
        self.name = name
        self.secret = secret
        self.provider = provider
    def in_cooldown(self, now=None):
        return False
    def is_disabled(self):
        return False
    def health_state(self, now=None):
        return None


class _StubPool:
    async def record_success(self, *a, **k):
        pass
    async def record_failure(self, *a, **k):
        pass
    async def cooldown_key(self, *a, **k):
        pass


class _StubRouter:
    policy = SelectionPolicy.ROUND_ROBIN  # engine 記 log 會讀 rtr.policy
    def __init__(self, dec):
        self._dec = dec
    def select_model_and_key(self, *a, **k):
        return self._dec


def _patch_engine(monkeypatch, key):
    dec = RoutingDecision(selected_model="gpt-4o", selected_key=key,
                          provider="openai", is_fallback=False, reason="test")
    # engine 呼叫 _router.get_router().select_model_and_key(...)
    # 測試環境未 init_router（global router=None）→ 會落 legacy branch。
    # 直接 patch get_router 返 stub，避開對 Router class 內部嘅依賴。
    monkeypatch.setattr(_engine._router, "get_router", lambda: _StubRouter(dec))
    async def _noop_charge(*a, **k):
        return None
    monkeypatch.setattr(_engine, "_charge_budget", _noop_charge)
    monkeypatch.setattr(_engine, "POOL", _StubPool())
    monkeypatch.setattr(_engine._metrics.metrics, "record", lambda *a, **k: None)
    cap = _CapClient()
    monkeypatch.setattr(_engine, "make_client", lambda provider, *_a, **_kw: cap)
    return cap


def test_x_keyrelay_agent_header_injected(monkeypatch):
    aid = db.add_agent("MyAgent", "custom")
    try:
        key = _StubKey()
        cap = _patch_engine(monkeypatch, key)
        asyncio.run(_engine.handle(
            "openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            agent_id=aid))
        assert cap.calls, "upstream post 從來冇 call"
        assert cap.calls[0]["headers"].get("X-KeyRelay-Agent") == "MyAgent"
    finally:
        with db._conn() as c:
            c.execute("DELETE FROM agents WHERE id=?", (aid,))


def test_header_overwrites_spoofed_client_value(monkeypatch):
    key = _StubKey()
    cap = _patch_engine(monkeypatch, key)
    # serialize_request 自帶個假 X-KeyRelay-Agent，證明 engine 會 overwrite
    real_serialize = _engine.P.get_adapter("openai").serialize_request
    def spoof(nr, secret):
        path, headers, body = real_serialize(nr, secret)
        headers["X-KeyRelay-Agent"] = "EVIL"
        return path, headers, body
    monkeypatch.setattr(_engine.P.get_adapter("openai"), "serialize_request", spoof)
    monkeypatch.setattr(db, "get_agent", lambda a: {"name": "RealAgent"})
    asyncio.run(_engine.handle(
        "openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
        agent_id=99))
    assert cap.calls[0]["headers"]["X-KeyRelay-Agent"] == "RealAgent"

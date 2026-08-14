"""Phase 2 自動掃描連接狀態測試（P1）：GET /api/agents/scan 真·探測 + 持久化。

重點：
- _probe_agent：未配置 URL → misconfigured；收到 HTTP → connected；連唔到 → error
- _effective_status：已掃描精細狀態優先；未掃描（pending/configured）粗分
- /api/agents/scan：對每個 agent 探測並持久化 status + last_seen
"""
import httpx

from server import db
import server.main as _m

ORIGIN = _m.config.EXPECTED_ORIGIN

# capture 真·Client（import 時），避免 patch httpx.Client 後 factory 遞歸
_REAL_CLIENT = httpx.Client


def _patch_httpx(monkeypatch, handler):
    """將 _probe_agent 內嘅 httpx.Client 換成 MockTransport，唔出真·網。"""
    def factory(**kwargs):
        return _REAL_CLIENT(transport=httpx.MockTransport(handler),
                            trust_env=False, timeout=3.0, follow_redirects=False)
    monkeypatch.setattr(_m.httpx, "Client", factory)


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


# ---------------- _probe_agent 單元 ----------------

def test_probe_no_url():
    assert _m._probe_agent({"api_base_url": ""})["status"] == "misconfigured"
    assert _m._probe_agent({"api_base_url": "ftp://x"})["status"] == "misconfigured"


def test_probe_connected_unit(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={})
    _patch_httpx(monkeypatch, handler)
    res = _m._probe_agent({"api_base_url": "https://x.com/v1"})
    assert res["status"] == "connected"
    assert isinstance(res["latency_ms"], (int, float))


def test_probe_error_unit(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("boom")
    _patch_httpx(monkeypatch, handler)
    res = _m._probe_agent({"api_base_url": "https://x.com/v1"})
    assert res["status"] == "error"
    assert res["latency_ms"] is None


def test_probe_degraded_on_5xx(monkeypatch):
    def handler(request):
        return httpx.Response(503, json={})
    _patch_httpx(monkeypatch, handler)
    res = _m._probe_agent({"api_base_url": "https://x.com/v1"})
    assert res["status"] == "degraded"


# ---------------- _effective_status 單元 ----------------

def test_effective_status_precedence():
    # 精細狀態優先
    assert _m._effective_status({"status": "connected", "credential_id": None}) == "connected"
    assert _m._effective_status({"status": "degraded", "credential_id": 5}) == "degraded"
    assert _m._effective_status({"status": "error", "credential_id": 5}) == "error"
    # 未掃描（預設 pending/configured）粗分
    assert _m._effective_status({"status": "pending", "credential_id": None}) == "pending"


# ---------------- scan endpoint 整合 ----------------

def test_scan_connected_persists(client, monkeypatch):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    r = client.post("/api/agents",
                    json={"name": "a1", "type": "custom", "api_base_url": "https://api.example.com/v1"},
                    headers=h)
    assert r.status_code == 200
    aid = r.json()["id"]

    def handler(request):
        return httpx.Response(200, json={})
    _patch_httpx(monkeypatch, handler)

    rs = client.get("/api/agents/scan", headers=h)
    assert rs.status_code == 200
    body = rs.json()
    assert "scanned_at" in body
    ag = body["agents"][0]
    assert ag["id"] == aid
    assert ag["status"] == "connected"
    assert isinstance(ag["latency_ms"], (int, float))

    # 持久化：list 都見 connected
    r2 = client.get("/api/agents", headers=h)
    assert r2.json()["agents"][0]["status"] == "connected"
    _clear_agents()


def test_scan_error_persists(client, monkeypatch):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    client.post("/api/agents",
                json={"name": "e1", "type": "custom", "api_base_url": "https://unreachable.invalid/v1"},
                headers=h)

    def handler(request):
        raise httpx.ConnectError("boom")
    _patch_httpx(monkeypatch, handler)

    rs = client.get("/api/agents/scan", headers=h)
    assert rs.status_code == 200
    assert rs.json()["agents"][0]["status"] == "error"

    r2 = client.get("/api/agents", headers=h)
    assert r2.json()["agents"][0]["status"] == "error"
    _clear_agents()


def test_scan_misconfigured_no_network(client):
    s = _setup(client)
    h = _admin_headers(s)
    _clear_agents()
    client.post("/api/agents",
                json={"name": "m1", "type": "custom", "api_base_url": "not-a-url"},
                headers=h)
    rs = client.get("/api/agents/scan", headers=h)
    assert rs.status_code == 200
    assert rs.json()["agents"][0]["status"] == "misconfigured"
    _clear_agents()

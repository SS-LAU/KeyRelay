"""憑證 priority/weight 即時編輯：PATCH /api/vault/{cid} + PUT 唔 reset regression + health_summary 含 priority/weight"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from server.main import app
from server.proxy.keypool import KeyPool

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def _setup_admin(client):
    r = client.post(
        "/api/setup",
        json={"password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"},
        headers=ORIGIN,
    )
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['session']}", "Origin": ORIGIN["Origin"]}


def _add_cred(client, h, **over):
    payload = {
        "name": "k1", "category": "OpenAI", "tags": ["prod"], "secret": "sk-test-123",
        "expiry": "2026-12-01", "provider": "openai", "models": ["gpt-4o"],
        "priority": 3, "weight": 2,
    }
    payload.update(over)
    r = client.post("/api/vault", json=payload, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_patch_routing_updates_priority_weight():
    """PATCH 只改 priority / weight，唔掂其他欄位"""
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        cid = _add_cred(c, h, priority=3, weight=2)
        r = c.patch(f"/api/vault/{cid}", json={"priority": 9}, headers=h)
        assert r.status_code == 200
        assert r.json()["priority"] == 9
        items = c.get("/api/vault", headers=h).json()["items"]
        it = next(x for x in items if x["id"] == cid)
        assert it["priority"] == 9
        assert it["weight"] == 2  # 維持不變
        r2 = c.patch(f"/api/vault/{cid}", json={"weight": 5}, headers=h)
        assert r2.status_code == 200
        assert r2.json()["weight"] == 5


def test_patch_routing_requires_a_field():
    """priority / weight 都唔送 → 400"""
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        cid = _add_cred(c, h)
        r = c.patch(f"/api/vault/{cid}", json={}, headers=h)
        assert r.status_code == 400


def test_patch_routing_validates_range():
    """priority < 0 或 weight < 1 → 400"""
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        cid = _add_cred(c, h)
        assert c.patch(f"/api/vault/{cid}", json={"priority": -1}, headers=h).status_code == 400
        assert c.patch(f"/api/vault/{cid}", json={"weight": 0}, headers=h).status_code == 400


def test_patch_routing_requires_ownership():
    """唔係自己嘅 key → 403（admin 例外，但 viewer 要 owner）"""
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        cid = _add_cred(c, h)
        # 建 viewer + login
        c.post("/api/users", json={"username": "bob", "password": "ViewerPass1", "role": "viewer"}, headers=h)
        btok = c.post("/api/login", json={"username": "bob", "password": "ViewerPass1"}, headers=ORIGIN).json()["session"]
        bh = {**ORIGIN, "Authorization": f"Bearer {btok}"}
        r = c.patch(f"/api/vault/{cid}", json={"priority": 9}, headers=bh)
        assert r.status_code == 403


def test_put_preserves_routing_fields():
    """regression：舊 PUT 漏 pass priority/weight → 編輯會 reset 成 0/1；修正後應保留送出值"""
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        cid = _add_cred(c, h, priority=7, weight=4)
        r = c.put(
            f"/api/vault/{cid}",
            json={"name": "k1", "category": "OpenAI", "tags": ["prod"], "secret": "",
                  "expiry": "2026-12-01", "provider": "openai", "models": ["gpt-4o"],
                  "priority": 7, "weight": 4},
            headers=h,
        )
        assert r.status_code == 200
        items = c.get("/api/vault", headers=h).json()["items"]
        it = next(x for x in items if x["id"] == cid)
        assert it["priority"] == 7
        assert it["weight"] == 4


def test_vault_list_includes_priority_weight():
    """/api/vault 回傳要含 priority/weight（前端表格 source）"""
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        cid = _add_cred(c, h, priority=5, weight=3)
        items = c.get("/api/vault", headers=h).json()["items"]
        it = next(x for x in items if x["id"] == cid)
        assert it["priority"] == 5
        assert it["weight"] == 3


def test_health_summary_includes_priority_weight():
    """to_health_dict 要含 priority/weight，vault 表先有值可編輯"""
    pool = KeyPool()
    pool.load([{"id": 1, "name": "a", "provider": "openai", "secret": "s",
                "models": ["gpt-4o"], "priority": 5, "weight": 3}])
    d = pool.health_summary()[0]
    assert d["priority"] == 5
    assert d["weight"] == 3

"""#3d viewer owner-scoping 後端測試。

驗證 viewer 經聚合端點只見到自己 owner 嘅 key：
- /api/metrics（by_key + 聚合 totals + by_provider）
- /api/budget
- /api/balances（owner_ids 過濾）
- /api/balances/by-key/{id}（viewer 讀他人 key → 403）
- /api/metrics/history（by_key 過濾）
admin 唔受影響（見全部）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
import server.proxy.metrics as _metrics
import server.db as db
from server.proxy import engine as _engine
from server.main import app

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def _setup_admin(c):
    r = c.post("/api/setup", json={"password": "TestAdmin123", "confirm": "TestAdmin123",
                                    "username": "admin"}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['session']}", "Origin": ORIGIN["Origin"]}


def _create_viewer(c, h, username="bob"):
    r = c.post("/api/users", json={"username": username, "password": "ViewerPass1",
                                    "role": "viewer"}, headers=h)
    assert r.status_code == 200, r.text
    uid = r.json()["id"]
    lg = c.post("/api/login", json={"username": username, "password": "ViewerPass1"},
                headers=ORIGIN).json()
    vh = {**ORIGIN, "Authorization": f"Bearer {lg['session']}"}
    return uid, vh


def _add_cred(c, h, owner_id=None, **over):
    payload = {"name": "k", "category": "OpenAI", "tags": ["prod"], "secret": "sk-test-123",
               "expiry": "2026-12-01", "provider": "openai", "models": ["gpt-4o"],
               "priority": 3, "weight": 2}
    payload.update(over)
    if owner_id is not None:
        payload["owner_id"] = owner_id
    r = c.post("/api/vault", json=payload, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _record(cid, name, provider="openai"):
    _metrics.metrics.record(key_id=cid, key_name=name, provider=provider, status=200,
                            duration_ms=10.0, tokens={"prompt_tokens": 10, "completion_tokens": 5},
                            cost_usd=0.01)


def test_metrics_scope_viewer_sees_only_owned():
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        uid_b, vh = _create_viewer(c, h, "bob")
        cid_a = _add_cred(c, h)                  # owner = admin
        cid_b = _add_cred(c, h, owner_id=uid_b)  # owner = bob
        _record(cid_a, "A")
        _record(cid_b, "B")

        admin_snap = c.get("/api/metrics", headers=h).json()
        assert str(cid_a) in admin_snap["by_key"]
        assert str(cid_b) in admin_snap["by_key"]

        v_snap = c.get("/api/metrics", headers=vh).json()
        assert str(cid_b) in v_snap["by_key"]
        assert str(cid_a) not in v_snap["by_key"]
        # 聚合只計 owned key
        assert v_snap["total_requests"] == 1
        assert v_snap["tokens"]["total"] == 15
        assert v_snap["tokens"]["prompt"] == 10
        assert v_snap["tokens"]["completion"] == 5
        assert v_snap["cost_usd"] == 0.01
        assert "openai" in v_snap["by_provider"]
        assert len(v_snap["by_key"]) == 1


def test_budget_scope_viewer_sees_only_owned():
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        uid_b, vh = _create_viewer(c, h, "bob")
        cid_a = _add_cred(c, h)
        cid_b = _add_cred(c, h, owner_id=uid_b)
        c.post("/api/budget", json={"key_id": cid_a, "limit_usd": 5.0}, headers=h)
        c.post("/api/budget", json={"key_id": cid_b, "limit_usd": 5.0}, headers=h)

        admin_b = c.get("/api/budget", headers=h).json()["budgets"]
        admin_ids = {s["key_id"] for s in admin_b}
        # admin 唔受 owner-scoping 影響：兩個 key 都要見到（full suite 下 key_balances/tracker 會累積其他 test 數據）
        assert cid_a in admin_ids and cid_b in admin_ids
        v_b = c.get("/api/budget", headers=vh).json()["budgets"]
        assert {s["key_id"] for s in v_b} == {cid_b}  # viewer 只見自己


def test_balances_scope_viewer_sees_only_owned():
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        uid_b, vh = _create_viewer(c, h, "bob")
        cid_a = _add_cred(c, h)
        cid_b = _add_cred(c, h, owner_id=uid_b)
        db.upsert_balance(key_id=cid_a, model="gpt-4o", provider="openai",
                          rpm_remaining=10, rpm_limit=100, tpm_remaining=10, tpm_limit=100,
                          reset_at="2099-01-01T00:00:00Z", balance_pct=10.0)
        db.upsert_balance(key_id=cid_b, model="gpt-4o", provider="openai",
                          rpm_remaining=10, rpm_limit=100, tpm_remaining=10, tpm_limit=100,
                          reset_at="2099-01-01T00:00:00Z", balance_pct=10.0)

        # per_page 拉晒所有 balance（endpoint 有分頁，full suite 下 key_balances 累積 >1 頁）
        admin_bal = c.get("/api/balances", params={"per_page": 1000}, headers=h).json()["data"]
        admin_bal_ids = {row["key_id"] for row in admin_bal}
        # admin 唔受 owner-scoping 影響：兩個 key 都要見到
        assert cid_a in admin_bal_ids and cid_b in admin_bal_ids
        v_bal = c.get("/api/balances", params={"per_page": 1000}, headers=vh).json()["data"]
        assert {row["key_id"] for row in v_bal} == {cid_b}  # viewer 只見自己


def test_balances_by_key_forbidden_for_other_viewer_key():
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        uid_b, vh = _create_viewer(c, h, "bob")
        cid_a = _add_cred(c, h)                 # admin owns
        cid_b = _add_cred(c, h, owner_id=uid_b)  # bob owns
        assert c.get(f"/api/balances/by-key/{cid_b}", headers=vh).status_code == 200
        assert c.get(f"/api/balances/by-key/{cid_a}", headers=vh).status_code == 403
        assert c.get(f"/api/balances/by-key/{cid_a}", headers=h).status_code == 200


def test_metrics_history_scope_viewer():
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        h = _setup_admin(c)
        uid_b, vh = _create_viewer(c, h, "bob")
        cid_a = _add_cred(c, h)
        cid_b = _add_cred(c, h, owner_id=uid_b)
        _record(cid_a, "A")
        _record(cid_b, "B")
        _engine.take_snapshot()

        # 跨所有 snapshot 行聚合（startup 會寫一行空 snapshot，唔影響 owner filter 驗證）
        v_hist = c.get("/api/metrics/history", params={"granularity": "hourly"}, headers=vh).json()
        v_keys = set()
        for row in v_hist["data"]:
            v_keys |= {item["key"] for item in row["by_key"]}
        assert str(cid_a) not in v_keys
        assert str(cid_b) in v_keys

        a_hist = c.get("/api/metrics/history", params={"granularity": "hourly"}, headers=h).json()
        a_keys = set()
        for row in a_hist["data"]:
            a_keys |= {item["key"] for item in row["by_key"]}
        assert str(cid_a) in a_keys
        assert str(cid_b) in a_keys

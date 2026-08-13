"""Phase 2D-2 token revocation 驗證。

覆蓋：自己 logout / admin 踢 user（epoch）/ 全員登出 / 指定 jti 黑名單 /
revoked jti 持久化落 db。
"""
import server.db as db
import server.jwt as _jwt
from fastapi.testclient import TestClient

ORIGIN = "http://127.0.0.1:18317"


def _setup(client: TestClient) -> str:
    r = client.post("/api/setup", json={"password": "TestPass123", "confirm": "TestPass123",
                                        "username": "admin"}, headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()["session"]


def _login(client: TestClient, username: str, password: str) -> str:
    r = client.post("/api/login", json={"username": username, "password": password},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()["session"]


def test_revoke_self_logout(client: TestClient):
    tok = _setup(client)
    h = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN}
    # 廢自己當前 token
    r = client.post("/api/auth/revoke", json={}, headers=h)
    assert r.status_code == 200 and r.json()["scope"] == "self"
    # 舊 token 而家 401
    assert client.get("/api/me", headers=h).status_code == 401


def test_admin_revoke_user_epoch(client: TestClient):
    tok = _setup(client)
    ah = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN}
    created = client.post("/api/users", json={"username": "bob", "password": "ViewerPass1",
                                             "role": "viewer"}, headers=ah)
    assert created.status_code == 200
    bob_id = created.json()["id"]
    btok = _login(client, "bob", "ViewerPass1")
    bh = {"Authorization": f"Bearer {btok}", "Origin": ORIGIN}
    # admin 廢 bob 全部 token
    r = client.post("/api/auth/revoke", json={"user_id": bob_id}, headers=ah)
    assert r.status_code == 200 and r.json()["scope"] == "user"
    # bob token 而家 401
    assert client.get("/api/me", headers=bh).status_code == 401
    # admin 自己仲喺度
    assert client.get("/api/me", headers=ah).status_code == 200


def test_admin_revoke_all(client: TestClient):
    tok = _setup(client)
    ah = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN}
    r = client.post("/api/auth/revoke-all", json={}, headers=ah)
    assert r.status_code == 200 and r.json()["scope"] == "all"
    # 全員（含 admin 自己）都 401
    assert client.get("/api/me", headers=ah).status_code == 401


def test_revoke_specific_jti_only(client: TestClient):
    tok = _setup(client)
    ah = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN}
    jti = _jwt.verify(tok, _jwt.get_secret())["jti"]
    r = client.post("/api/auth/revoke", json={"jti": jti}, headers=ah)
    assert r.status_code == 200 and r.json()["scope"] == "jti"
    # 得呢個 jti 廢，token 失效
    assert client.get("/api/me", headers=ah).status_code == 401


def test_revoked_jti_persisted_to_db(client: TestClient):
    tok = _setup(client)
    ah = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN}
    jti = _jwt.verify(tok, _jwt.get_secret())["jti"]
    client.post("/api/auth/revoke", json={"jti": jti}, headers=ah)
    # db 黑名單有記錄（證實持久化，唔係淨係喺記憶體）
    assert jti in db.load_revoked_jtis()


def test_non_admin_cannot_revoke_others_jti(client: TestClient):
    tok = _setup(client)
    ah = {"Authorization": f"Bearer {tok}", "Origin": ORIGIN}
    created = client.post("/api/users", json={"username": "bob", "password": "ViewerPass1",
                                             "role": "viewer"}, headers=ah)
    bob_id = created.json()["id"]
    btok = _login(client, "bob", "ViewerPass1")
    bh = {"Authorization": f"Bearer {btok}", "Origin": ORIGIN}
    admin_jti = _jwt.verify(tok, _jwt.get_secret())["jti"]
    # viewer 想廢 admin 嘅 token → 403
    r = client.post("/api/auth/revoke", json={"jti": admin_jti}, headers=bh)
    assert r.status_code == 403
    # viewer 可以廢自己
    r2 = client.post("/api/auth/revoke", json={}, headers=bh)
    assert r2.status_code == 200 and r2.json()["scope"] == "self"

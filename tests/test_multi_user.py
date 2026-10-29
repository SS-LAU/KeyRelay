"""Phase 2D-1 / 2D-2 驗證：Multi-user + JWT + RBAC + per-user vault 隔離。

- JWT 登入（/api/login）取代舊 session
- per-user 擁有權：viewer 只見自己嘅 key，admin 見全部
- RBAC：viewer 唔可以寫 key / 唔可以睇其他人嘅 key / 唔可以管理 user
"""
import sys, os
KEYRELAY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KEYRELAY not in sys.path:
    sys.path.insert(0, KEYRELAY)

import server.config as config

# ⚠️ 呢個檔**唔可以**喺 import 階段改 `config.DB_PATH` 去自己個 /tmp DB。
# config 係全 suite 共享嘅模組，import 階段改佢會永久污染其他所有 test，
# 令 conftest 嘅「絕對唔准寫入真實 vault.db」安全閘對成個 suite 失效
# （2026-10-29 實測：全 suite 442 errors，全部係安全閘開火）。
# 隔離唔使自己搞：conftest 嘅 autouse `clean_state()` 每個 test 前後都會
# 洗乾淨 credentials/users/vault_meta/events → 每個 test 本身已經係乾淨 DB。

import server.db as db
import server.proxy.engine as engine

from fastapi.testclient import TestClient
from server.main import app

ORIGIN = "http://127.0.0.1:18317"


def _reset():
    engine.lock()
    import server.main as _m
    _m.UNLOCKED["dek"] = None
    db.set_proxy_token_hash(None)
    with db._conn() as c:
        c.execute("DELETE FROM credentials")
        c.execute("DELETE FROM users")
        c.execute("DELETE FROM vault_meta")
    import server.proxy.metrics as _metrics
    _metrics.metrics.reset()


def _setup_admin(c):
    r = c.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret",
                                   "username": "admin"}, headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _login(c, username, password):
    r = c.post("/api/login", json={"username": username, "password": password},
               headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()["session"]


def _hdr(token):
    return {"X-Session-Token": token, "Origin": ORIGIN}


def test_jwt_login_and_me():
    _reset()
    with TestClient(app, base_url=ORIGIN) as c:
        s = _setup_admin(c)
        tok = s["session"]
        # JWT 可攞 /api/me
        me = c.get("/api/me", headers=_hdr(tok))
        assert me.status_code == 200 and me.json()["role"] == "admin"
        # /api/login 用同一密碼攞新 JWT（同一秒內 payload 相同 → token 會一樣，只驗證可登入）
        tok2 = _login(c, "admin", "sup3rsecret")
        assert tok2
        # jti：即使同秒 mint（iat/exp 相同），兩個 token 都唔會 byte-identical
        assert tok != tok2
        # 垃圾密碼 → 401
        bad = c.post("/api/login", json={"username": "admin", "password": "wrong"}, headers={"Origin": ORIGIN})
        assert bad.status_code == 401


def test_jti_unique_and_verifiable():
    """jti 令每個 JWT 唯一（同秒 mint 都唔會 byte-identical），且 verify 後可攞到 jti。"""
    import server.jwt as _jwt
    secret = "test-secret"
    claims = {"sub": 1, "role": "admin"}
    t1 = _jwt.create(claims, secret)
    t2 = _jwt.create(claims, secret)
    assert t1 != t2, "同 claims 兩次 create 必須出唔同 token（jti 唯一）"
    p1 = _jwt.verify(t1, secret)
    p2 = _jwt.verify(t2, secret)
    assert p1["jti"] and p2["jti"] and p1["jti"] != p2["jti"]
    assert p1["sub"] == 1 and p1["role"] == "admin"


def test_per_user_ownership_isolation():
    _reset()
    with TestClient(app, base_url=ORIGIN) as c:
        s = _setup_admin(c)
        admin_tok = s["session"]
        # admin 起一個 viewer
        r = c.post("/api/users", json={"username": "viewer1", "password": "view3rpass", "role": "viewer"},
                   headers=_hdr(admin_tok))
        assert r.status_code == 200, r.text
        viewer_tok = _login(c, "viewer1", "view3rpass")

        # admin 加 key A（owner=admin）
        c.post("/api/vault", json={"name": "admin-key", "secret": "sk-admin", "provider": "openai", "models": ["gpt-4o"]},
               headers=_hdr(admin_tok))
        # viewer 加 key B（owner=viewer1）
        c.post("/api/vault", json={"name": "viewer-key", "secret": "sk-viewer", "provider": "anthropic", "models": ["claude-sonnet-4-0"]},
               headers=_hdr(viewer_tok))

        # admin 見到兩條
        admin_list = c.get("/api/vault", headers=_hdr(admin_tok)).json()["items"]
        assert {i["name"] for i in admin_list} == {"admin-key", "viewer-key"}
        # viewer 只見自己條
        viewer_list = c.get("/api/vault", headers=_hdr(viewer_tok)).json()["items"]
        assert [i["name"] for i in viewer_list] == ["viewer-key"]


def test_rbac_viewer_cannot_read_others_key():
    _reset()
    with TestClient(app, base_url=ORIGIN) as c:
        s = _setup_admin(c)
        admin_tok = s["session"]
        c.post("/api/users", json={"username": "viewer1", "password": "view3rpass", "role": "viewer"},
               headers=_hdr(admin_tok))
        viewer_tok = _login(c, "viewer1", "view3rpass")

        # admin 加 key，搵 id
        add = c.post("/api/vault", json={"name": "admin-key", "secret": "sk-admin", "provider": "openai", "models": ["gpt-4o"]},
                     headers=_hdr(admin_tok))
        cid = add.json()["id"]

        # viewer 想攞 admin key 嘅 secret → 403
        r = c.get(f"/api/vault/{cid}/secret", headers=_hdr(viewer_tok))
        assert r.status_code == 403, r.text
        # viewer 想刪 admin key → 403
        r2 = c.delete(f"/api/vault/{cid}", headers=_hdr(viewer_tok))
        assert r2.status_code == 403, r2.text
        # admin 可以
        assert c.get(f"/api/vault/{cid}/secret", headers=_hdr(admin_tok)).status_code == 200


def test_rbac_viewer_cannot_manage_users():
    _reset()
    with TestClient(app, base_url=ORIGIN) as c:
        s = _setup_admin(c)
        admin_tok = s["session"]
        c.post("/api/users", json={"username": "viewer1", "password": "view3rpass", "role": "viewer"},
               headers=_hdr(admin_tok))
        viewer_tok = _login(c, "viewer1", "view3rpass")
        # viewer 想建 user → 403
        r = c.post("/api/users", json={"username": "evil", "password": "evil1234", "role": "admin"},
                   headers=_hdr(viewer_tok))
        assert r.status_code == 403, r.text
        # viewer 想 set budget → 403（budget POST 要 admin）
        r2 = c.post("/api/budget", json={"key_id": 1, "limit_usd": 1.0}, headers=_hdr(viewer_tok))
        assert r2.status_code == 403, r2.text


def test_admin_sees_all_users():
    _reset()
    with TestClient(app, base_url=ORIGIN) as c:
        s = _setup_admin(c)
        admin_tok = s["session"]
        c.post("/api/users", json={"username": "viewer1", "password": "view3rpass", "role": "viewer"},
               headers=_hdr(admin_tok))
        users = c.get("/api/users", headers=_hdr(admin_tok)).json()["users"]
        names = {u["username"] for u in users}
        assert names == {"admin", "viewer1"}
        # viewer 唔可以 list users
        viewer_tok = _login(c, "viewer1", "view3rpass")
        assert c.get("/api/users", headers=_hdr(viewer_tok)).status_code == 403

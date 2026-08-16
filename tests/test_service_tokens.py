"""Phase 2E Service Token（M2M 長期憑證）測試。

覆蓋要點：
- 生成：plaintext 只返一次（64 hex）+ DB 只存 sha256 hash
- resolve：token → {id, integration, scopes}；錯 / 畸形 token → None
- 最小權限：integration 預設 scope；缺 scope → 403
- **豁免 15 分鐘閒置自鎖**：vault 上鎖（UNLOCKED['dek']=None）後 service token 照行 200
- **origin_guard 豁免**：M2M 客戶端冇 Origin header 都唔會 403
- 撤銷 / 過期 / 刪除：即時失效（401 或 403，總之唔會通）
- 權限邊界：service token 唔可以行寫入端點、唔可以自我發卡
- 管理端點：admin 專用，viewer / service 一律 403
"""
from server import db
import server.main as _m

ORIGIN = _m.config.EXPECTED_ORIGIN


def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], "Origin": ORIGIN}


def _mk(client, h, integration="tooljet", **kw):
    body = {"name": f"{integration}-1", "integration": integration}
    body.update(kw)
    r = client.post("/api/service-tokens", json=body, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------- 生成 / 儲存契約 ----------------

def test_create_returns_plaintext_once_and_stores_hash_only(client):
    h = _admin_headers(_setup(client))
    out = _mk(client, h, "tooljet")
    tok = out["token"]
    assert len(tok) == 64                      # 32-byte CSPRNG hex
    assert out["prefix"] == tok[:8]
    # list / get 永遠唔會再吐 plaintext 或 hash
    lst = client.get("/api/service-tokens", headers=h).json()["service_tokens"]
    assert len(lst) == 1
    assert "token" not in lst[0] and "token_hash" not in lst[0]
    got = client.get(f"/api/service-tokens/{out['id']}", headers=h).json()
    assert "token" not in got and "token_hash" not in got
    # DB 入面只有 hash，唔等於 plaintext
    with db._conn() as c:
        row = c.execute("SELECT token_hash FROM service_tokens WHERE id=?", (out["id"],)).fetchone()
    assert row["token_hash"] and row["token_hash"] != tok


def test_resolve_maps_token_to_scopes(client):
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "workbuddy")["token"]
    info = db.resolve_service_token(tok)
    assert info is not None
    assert info["integration"] == "workbuddy"
    assert "webhook:send" in info["scopes"]
    # 錯 token / 畸形 token 唔可以 500
    assert db.resolve_service_token("deadbeef" * 16) is None
    assert db.resolve_service_token("not-hex-at-all") is None
    assert db.resolve_service_token("") is None


def test_integration_presets_are_minimal(client):
    h = _admin_headers(_setup(client))
    tj = _mk(client, h, "tooljet")
    wb = _mk(client, h, "workbuddy")
    # ToolJet 純讀：唔應該有任何 webhook 權限
    assert set(tj["scopes"]) == set(db.INTEGRATION_SCOPES["tooljet"])
    assert not [s for s in tj["scopes"] if s.startswith("webhook")]
    # WorkBuddy 有 webhook 但冇 users:read / budget:read
    assert "webhook:send" in wb["scopes"] and "webhook:receive" in wb["scopes"]
    assert "users:read" not in wb["scopes"]
    # 兩者都冇任何 write scope（白名單本身就冇 write）
    assert not [s for s in tj["scopes"] + wb["scopes"] if s.endswith(":write")]


def test_unknown_scope_rejected(client):
    h = _admin_headers(_setup(client))
    r = client.post("/api/service-tokens",
                    json={"name": "x", "integration": "custom", "scopes": ["vault:steal"]},
                    headers=h)
    assert r.status_code == 400
    assert "unknown scope" in r.text


# ---------------- M2M 核心：冇 Origin + vault 上鎖都要行得通 ----------------

def test_works_without_origin_header(client):
    """M2M 客戶端（ToolJet / curl）唔經瀏覽器，冇 Origin header 都唔應該 403。"""
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "tooljet")["token"]
    r = client.get("/api/metrics", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.text


def test_survives_idle_lock(client):
    """本次改動嘅核心：15 分鐘閒置自鎖（dek=None）之後，service token 仍然攞到讀取資料。"""
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "tooljet")["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/metrics", headers=hdr).status_code == 200
    # 模擬閒置自鎖
    _m.UNLOCKED["dek"] = None
    assert client.get("/api/metrics", headers=hdr).status_code == 200
    assert client.get("/api/health", headers=hdr).status_code == 200
    assert client.get("/api/agents", headers=hdr).status_code == 200
    assert client.get("/api/dashboard", headers=hdr).status_code == 200
    # 對照組：人類 JWT 上鎖後照舊 401（原有安全行為唔可以放鬆）
    assert client.get("/api/metrics", headers=h).status_code == 401


def test_x_api_key_header_equivalent(client):
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "tooljet")["token"]
    assert client.get("/api/health", headers={"x-api-key": tok}).status_code == 200


# ---------------- 最小權限邊界 ----------------

def test_missing_scope_is_403(client):
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "workbuddy")["token"]   # 冇 users:read / budget:read
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/users", headers=hdr).status_code == 403
    assert client.get("/api/budget", headers=hdr).status_code == 403
    assert client.get("/api/agents", headers=hdr).status_code == 200  # 有 agents:read


def test_service_token_cannot_write(client):
    """service token 唔可以改 vault / users / agents，亦唔可以攞明文 secret。"""
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "tooljet")["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.post("/api/vault", json={"name": "x", "secret": "sk-1"},
                       headers=hdr).status_code in (401, 403)
    assert client.post("/api/users", json={"username": "u2", "password": "pw123456"},
                       headers=hdr).status_code in (401, 403)
    assert client.post("/api/agents", json={"name": "a", "type": "custom"},
                       headers=hdr).status_code in (401, 403)
    assert client.get("/api/vault", headers=hdr).status_code in (401, 403)


def test_service_token_cannot_self_issue(client):
    """唔准自我發卡 / 自我升權：service token 行唔到管理端點。"""
    h = _admin_headers(_setup(client))
    tok = _mk(client, h, "tooljet")["token"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.post("/api/service-tokens", json={"name": "evil", "integration": "custom"},
                       headers=hdr).status_code in (401, 403)
    assert client.get("/api/service-tokens", headers=hdr).status_code in (401, 403)


# ---------------- 撤銷 / 過期 / 刪除 ----------------

def test_revoke_kills_token_immediately(client):
    h = _admin_headers(_setup(client))
    out = _mk(client, h, "tooljet")
    tok, sid = out["token"], out["id"]
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/metrics", headers=hdr).status_code == 200
    assert client.post(f"/api/service-tokens/{sid}/revoke", headers=h).status_code == 200
    assert db.resolve_service_token(tok) is None
    assert client.get("/api/metrics", headers=hdr).status_code in (401, 403)
    # 軟撤銷保留紀錄
    row = client.get(f"/api/service-tokens/{sid}", headers=h).json()
    assert row["active"] is False


def test_delete_removes_record(client):
    h = _admin_headers(_setup(client))
    out = _mk(client, h, "tooljet")
    assert client.delete(f"/api/service-tokens/{out['id']}", headers=h).status_code == 200
    assert client.get(f"/api/service-tokens/{out['id']}", headers=h).status_code == 404
    assert db.resolve_service_token(out["token"]) is None


def test_expired_token_rejected(client):
    h = _admin_headers(_setup(client))
    out = _mk(client, h, "tooljet", expiry="2020-01-01")
    assert db.resolve_service_token(out["token"]) is None
    r = client.get("/api/metrics", headers={"Authorization": f"Bearer {out['token']}"})
    assert r.status_code in (401, 403)


def test_patch_updates_scopes_and_active(client):
    h = _admin_headers(_setup(client))
    out = _mk(client, h, "custom")
    sid, tok = out["id"], out["token"]
    r = client.patch(f"/api/service-tokens/{sid}",
                     json={"scopes": ["metrics:read", "health:read"], "name": "renamed"},
                     headers=h)
    assert r.status_code == 200
    assert set(r.json()["scopes"]) == {"metrics:read", "health:read"}
    assert r.json()["name"] == "renamed"
    hdr = {"Authorization": f"Bearer {tok}"}
    assert client.get("/api/metrics", headers=hdr).status_code == 200
    assert client.get("/api/agents", headers=hdr).status_code == 403  # 冇 agents:read
    # 停用 → 即時失效
    client.patch(f"/api/service-tokens/{sid}", json={"active": False}, headers=h)
    assert client.get("/api/metrics", headers=hdr).status_code in (401, 403)


def test_use_count_and_last_used_tracked(client):
    h = _admin_headers(_setup(client))
    out = _mk(client, h, "tooljet")
    hdr = {"Authorization": f"Bearer {out['token']}"}
    for _ in range(3):
        client.get("/api/health", headers=hdr)
    row = client.get(f"/api/service-tokens/{out['id']}", headers=h).json()
    assert row["use_count"] >= 3
    assert row["last_used"]


# ---------------- 管理端點權限 ----------------

def test_manage_endpoints_admin_only(client):
    s = _setup(client)
    h = _admin_headers(s)
    # 開個 viewer
    client.post("/api/users", json={"username": "v1", "password": "pw123456", "role": "viewer"},
                headers=h)
    lg = client.post("/api/login", json={"username": "v1", "password": "pw123456"},
                     headers={"Origin": ORIGIN})
    assert lg.status_code == 200, lg.text
    vh = _admin_headers(lg.json())
    assert client.get("/api/service-tokens", headers=vh).status_code == 403
    assert client.post("/api/service-tokens", json={"name": "x", "integration": "custom"},
                       headers=vh).status_code == 403
    # /api/users 對人類仍然係 admin only（唔可以因為加咗 users:read scope 而放鬆）
    assert client.get("/api/users", headers=vh).status_code == 403
    # viewer 讀 metrics 仍然得（READONLY_SCOPES 有 metrics:read）
    assert client.get("/api/metrics", headers=vh).status_code == 200


def test_scopes_catalog_endpoint(client):
    h = _admin_headers(_setup(client))
    r = client.get("/api/service-tokens/scopes", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body["scopes"]) == set(db.SCOPES)
    assert "tooljet" in body["presets"] and "workbuddy" in body["presets"]


def test_origin_guard_still_blocks_unknown_token(client):
    """豁免只針對「有效 service token」——亂噏 Bearer + 錯 Origin 一定 403。"""
    _setup(client)
    r = client.get("/api/metrics", headers={"Authorization": "Bearer deadbeef",
                                           "Origin": "http://evil.example"})
    assert r.status_code == 403
    r2 = client.get("/api/metrics", headers={"Origin": "http://evil.example"})
    assert r2.status_code == 403


def test_origin_guard_allows_valid_human_jwt_with_foreign_origin(client):
    """人類 JWT 豁免（修 export 403 嘅根因）：真人登入後用 localhost / preview proxy
    呢類唔同 Origin 匯出 metrics，唔可以 403。auth 係 header-based（唔落 cookie），
    跨站攻擊者冇法自動附上受害者 token，所以放行安全。

    對照：錯 Origin + 唔帶有效 token 仍然 403（見 test_origin_guard_still_blocks_unknown_token）。
    """
    s = _setup(client)
    human_jwt = s["session"]  # 真人 JWT（admin，已解鎖 vault）
    # 模擬瀏覽器 Origin 唔等於 EXPECTED_ORIGIN（localhost / preview proxy / 唔同 port）
    hdr = {"Authorization": f"Bearer {human_jwt}", "Origin": "http://localhost:3000"}
    r = client.get("/api/export?type=metrics&format=csv", headers=hdr)
    # 唔係 origin 403；vault 已解鎖，預期直接通到 200（csv 落碟）
    assert r.status_code != 403, r.text
    assert r.status_code == 200, r.text
    assert r.headers.get("content-type", "").startswith("text/csv")


def test_origin_guard_allows_preauth_endpoints_with_foreign_origin(client):
    """根因修補（續）：foreign origin（preview proxy）一定要可以行 login / status，
    否則根本攞唔到 JWT，export 等真·端點永遠 403。呢啲係預認證 bootstrap 端點，
    本身就要密碼 / recovery key，唔使 origin 硬檢，DNS rebinding 對跨站攻擊者無用。
    """
    # status：未 setup 嘅新 vault，foreign origin 一樣要通（唔好 403）
    r = client.get("/api/status", headers={"Origin": "http://localhost:3000"})
    assert r.status_code != 403, r.text
    # login：foreign origin 唔可以 403（應該行到 auth 層，例如 vault 未建立 / 密碼錯）
    r2 = client.post("/api/login", json={"username": "x", "password": "y"},
                    headers={"Origin": "http://localhost:3000"})
    assert r2.status_code != 403, r2.text
    # 對照：export（真·資料端點，唔喺豁免名單）foreign origin 冇 token 仍然 403
    r3 = client.get("/api/export?type=metrics&format=csv",
                    headers={"Origin": "http://localhost:3000"})
    assert r3.status_code == 403, r3.text

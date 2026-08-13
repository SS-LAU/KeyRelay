"""QC 回歸測試（對應 user QC review 嘅 Critical/Major 修復）。

F19  備份匯入保留 provider / models
F11  活動中刷新 idle expiry（唔會活躍用家 15 分鐘硬被鎖）
F37  classify_status：2xx → SUCCESS（唔當 retry）、404 → NO_FAILOVER
F2   喺 test_proxy 已經驗證 proxy token constant-time；recovery key 改用 compare_digest
"""
import time

from server.main import app
from server import db, config
from server.proxy import provider

from test_proxy import _setup, _admin_headers, _add_key


# ---------------- F19：備份 round-trip 保留 provider / models ----------------
def test_backup_roundtrip_preserves_provider_models(client):
    s = _setup(client)
    _add_key(client, s, "anthropic", ["claude-sonnet-4-0", "claude-opus-4-0"])

    # 1) export
    r = client.get("/api/backup", headers=_admin_headers(s))
    assert r.status_code == 200, r.text
    backup = r.json()

    # 2) import 返去（會 DELETE + 重 INSERT）
    r2 = client.post("/api/backup", json=backup, headers=_admin_headers(s))
    assert r2.status_code == 200, r2.text

    # 3) 驗證 provider / models 冇被 drop（F19 舊版會變 openai / []）
    dek = db.unlock("sup3rsecret")
    creds = [c for c in db.list_creds(dek) if c["name"] == "anthropic-key"]
    assert creds, "import 後應有 anthropic key"
    c = creds[0]
    assert c["provider"] == "anthropic"
    assert c["models"] == ["claude-sonnet-4-0", "claude-opus-4-0"]


# ---------------- F11（2D 改版）：JWT 認證完整性 ----------------
def test_jwt_auth_integrity(client):
    s = _setup(client)
    hdr = _admin_headers(s)
    # 合法 JWT → 200
    r = client.get("/api/dashboard", headers=hdr)
    assert r.status_code == 200
    # /api/me 反映 admin 角色
    me = client.get("/api/me", headers=hdr)
    assert me.status_code == 200 and me.json()["role"] == "admin"

    # 垃圾 token → 401
    bad = dict(hdr)
    bad["X-Session-Token"] = "not.a.jwt"
    r2 = client.get("/api/dashboard", headers=bad)
    assert r2.status_code == 401

    # 缺 token（但有正確 Origin，避開 origin guard）→ 401
    r3 = client.get("/api/dashboard", headers={"Origin": "http://127.0.0.1:18317"})
    assert r3.status_code == 401

    # 未解鎖（lock 後） → 401（JWT 有效但 vault locked）
    client.post("/api/lock", headers=hdr)
    r4 = client.get("/api/dashboard", headers=hdr)
    assert r4.status_code == 401


# ---------------- F37：classify_status 成功/錯誤分類 ----------------
def test_classify_status_success_not_retry():
    # 2xx → SUCCESS（舊版錯當 RETRY → B2 會重試成功請求）
    assert provider.classify_status(200) == provider.FailureClass.SUCCESS
    assert provider.classify_status(201) == provider.FailureClass.SUCCESS
    # 4xx client error → 唔 failover 亦唔 disable
    assert provider.classify_status(400) == provider.FailureClass.NO_FAILOVER
    assert provider.classify_status(404) == provider.FailureClass.NO_FAILOVER
    # auth / rate-limit / server error 不變
    assert provider.classify_status(401) == provider.FailureClass.DISABLE
    assert provider.classify_status(403) == provider.FailureClass.DISABLE
    assert provider.classify_status(429) == provider.FailureClass.COOLDOWN
    assert provider.classify_status(500) == provider.FailureClass.RETRY
    assert provider.classify_status(503) == provider.FailureClass.RETRY
    assert provider.classify_status(408) == provider.FailureClass.RETRY

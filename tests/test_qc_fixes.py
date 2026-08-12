"""QC 回歸測試（對應 user QC review 嘅 Critical/Major 修復）。

F19  備份匯入保留 provider / models
F11  活動中刷新 idle expiry（唔會活躍用家 15 分鐘硬被鎖）
F37  classify_status：2xx → SUCCESS（唔當 retry）、404 → NO_FAILOVER
F2   喺 test_proxy 已經驗證 proxy token constant-time；recovery key 改用 compare_digest
"""
import time

from server.main import app, SESSIONS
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


# ---------------- F11：活動中刷新 idle expiry ----------------
def test_idle_refresh_on_activity(client, monkeypatch):
    t0 = 1_000_000.0
    clock = [t0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    # setup 喺 fake clock 下跑 → expiry = t0 + IDLE_TIMEOUT
    s = _setup(client)
    tok = s["session"]
    assert SESSIONS[tok]["expiry"] == t0 + config.IDLE_TIMEOUT

    # 過咗 100s，做一個 authenticated request（活躍）
    clock[0] = t0 + 100
    r = client.get("/api/dashboard", headers=_admin_headers(s))
    assert r.status_code == 200

    # expiry 應被刷新到 (t0+100) + IDLE_TIMEOUT，嚴格比原本遲
    assert SESSIONS[tok]["expiry"] == (t0 + 100) + config.IDLE_TIMEOUT
    assert SESSIONS[tok]["expiry"] > t0 + config.IDLE_TIMEOUT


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

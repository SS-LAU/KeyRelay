"""Per-key endpoint override + 供應商下拉 + DEK Keychain auto-unseal（回歸保護）。

背景（2026-09-06 實戰 bug）：自訂 gateway key（hcnsec / NVIDIA NIM / intern-ai 等
Anthropic 兼容站）打 `/v1/messages` 永遠返 upstream 403 "Request not allowed"。
根因：`engine.make_client(provider)` 淨按 provider 揀 config 預設 base_url，
**完全忽略 key 自己嘅 endpoint_base_url** → 請求靜默打去 api.anthropic.com，
攞住「唔屬於佢」嘅 key 自然被拒。同一 bug 亦影響 30s 排程探活（`probe_all`）。

配套改動（同一輪）：
  1. `engine.make_client(provider, endpoint_base_url)` —— key endpoint 優先，空先 fallback。
  2. `keypool.probe_all()` —— 探活都用 key endpoint。
  3. 憑證 modal 加「供應商」下拉（`#c-provider`）—— 之前 provider 只可由 discover 推斷，
     自訂站成日被判錯 provider → adapter 揀錯 → 連 endpoint 都唔會用。
  4. `db.save_dek_to_keychain()` —— 多用戶 migrate 後 KEK 派生路徑解唔開 DEK
     （vault salt 派生嘅 KEK 對唔上 per-user 加密嘅 DEK）→ auto-unseal 失效。
     改為 login 時已知 DEK 明文，直接交畀 macOS Keychain 保護。

呢組測試用 unit + 靜態接線 + API 三層守住上述四點，防日後重構靜默還原。
"""
from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import httpx
import pytest

from server import config, db, crypto
from server.proxy import engine, provider as P
from server.proxy.keypool import KeyPool

REPO = Path(__file__).resolve().parents[1]
INDEX = REPO / "static" / "index.html"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _load_pool(keys: list[dict]):
    p = KeyPool()
    p.load(keys)
    engine.POOL = p
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    db.set_proxy_token_hash("x")


class _FakeSecurity:
    """假 `security` CLI：模擬 macOS Keychain 嘅 add / find / delete。

    目的：測試唔好掂用家真 Keychain（`save_dek_to_keychain` 真跑會寫入系統）。
    """

    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def __call__(self, args, **kwargs):
        verb = args[1] if len(args) > 1 else ""
        svc = args[args.index("-s") + 1] if "-s" in args else ""
        acct = args[args.index("-a") + 1] if "-a" in args else ""
        key = (svc, acct)
        if verb == "add-generic-password":
            self.store[key] = args[args.index("-w") + 1]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if verb == "find-generic-password":
            if key not in self.store:
                raise subprocess.CalledProcessError(44, args, output="", stderr="not found")
            return subprocess.CompletedProcess(args, 0, stdout=self.store[key] + "\n", stderr="")
        if verb == "delete-generic-password":
            if key not in self.store:
                raise subprocess.CalledProcessError(44, args, output="", stderr="not found")
            del self.store[key]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected security verb: {verb}")


@pytest.fixture
def fake_keychain(monkeypatch):
    fake = _FakeSecurity()
    monkeypatch.setattr(db.subprocess, "run", fake)
    return fake


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _inline_js(html: str) -> str:
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert blocks, "index.html 搵唔到 inline <script>"
    return "\n".join(blocks)


# ==========================================================================
# 1. make_client —— per-key endpoint 優先
# ==========================================================================
@pytest.mark.parametrize("raw,expected", [
    ("https://gw.example.com/v1", "https://gw.example.com/v1"),
    ("https://gw.example.com/v1/", "https://gw.example.com/v1"),   # 尾斜線要剝
    ("  https://gw.example.com/v1  ", "https://gw.example.com/v1"),  # 前後空白
])
def test_make_client_uses_key_endpoint(raw, expected):
    cl = engine.make_client("anthropic", raw)
    try:
        # httpx 會幫 base_url 補尾斜線（path 空時），所以用 rstrip 比
        assert str(cl.base_url).rstrip("/") == expected
    finally:
        asyncio.run(cl.aclose())


def test_make_client_falls_back_to_config_default_when_blank():
    for blank in ("", "   ", None):
        cl = engine.make_client("anthropic", blank)
        try:
            assert str(cl.base_url) == config.ANTHROPIC_BASE_URL.rstrip("/") or \
                str(cl.base_url) == config.ANTHROPIC_BASE_URL
        finally:
            asyncio.run(cl.aclose())
        cl2 = engine.make_client("openai", blank)
        try:
            assert str(cl2.base_url).rstrip("/") == config.OPENAI_BASE_URL.rstrip("/")
        finally:
            asyncio.run(cl2.aclose())


def test_make_client_keeps_transport_hardening():
    """endpoint override 唔可以順手丟咗 trust_env=False / timeout（防死 proxy 攔截）。"""
    cl = engine.make_client("openai", "https://gw.example.com/v1")
    try:
        assert cl.trust_env is False
        assert cl.timeout.connect == config.PROXY_TIMEOUT or cl.timeout.read == config.PROXY_TIMEOUT
    finally:
        asyncio.run(cl.aclose())


# ==========================================================================
# 2. handle() / handle_stream() —— 真係將 key endpoint 傳落 make_client
# ==========================================================================
def test_handle_passes_key_endpoint_to_make_client(monkeypatch):
    """回歸核心：冇呢條 ＝ 自訂 gateway key 永遠打去 api.anthropic.com → 403。"""
    _load_pool([{"id": 1, "name": "hcnsec", "provider": "anthropic",
                 "secret": "sk-gw", "endpoint_base_url": "https://gw.internal/v1"}])

    captured = []

    def _spy(provider, endpoint_base_url=""):
        captured.append((provider, endpoint_base_url))
        return httpx.AsyncClient(transport=httpx.MockTransport(_ok_anthropic()),
                                 base_url="https://gw.internal/v1")

    monkeypatch.setattr(engine, "make_client", _spy)
    asyncio.run(engine.handle("anthropic", {"model": "claude-sonnet-4-0",
                                            "messages": [{"role": "user", "content": "hi"}]}))
    assert captured, "make_client 從來冇被 call"
    assert captured[0][1] == "https://gw.internal/v1"


def test_handle_without_key_endpoint_passes_empty(monkeypatch):
    """無 endpoint 嘅 key → 傳空串（fallback 去 config 預設），唔可以傳 None 炸。"""
    _load_pool([{"id": 2, "name": "plain", "provider": "openai", "secret": "sk-1"}])
    captured = []

    def _spy(provider, endpoint_base_url=""):
        captured.append((provider, endpoint_base_url))
        return httpx.AsyncClient(transport=httpx.MockTransport(_ok_openai()),
                                 base_url="http://mock")

    monkeypatch.setattr(engine, "make_client", _spy)
    asyncio.run(engine.handle("openai", {"model": "gpt-4o",
                                         "messages": [{"role": "user", "content": "hi"}]}))
    assert captured and captured[0][1] == ""


def _ok_anthropic():
    def handler(request):
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}],
                                         "model": "claude-sonnet-4-0",
                                         "usage": {"input_tokens": 1, "output_tokens": 1}})
    return handler


def _ok_openai():
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "model": "gpt-4o",
                                         "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    return handler


# ==========================================================================
# 3. probe_all —— 排程探活都用 key endpoint
# ==========================================================================
def test_probe_all_uses_key_endpoint(monkeypatch):
    _load_pool([
        {"id": 1, "name": "gw", "provider": "openai", "secret": "s1",
         "endpoint_base_url": "https://gw.internal/v1"},
        {"id": 2, "name": "plain", "provider": "openai", "secret": "s2"},
    ])
    bases: dict[str, str] = {}

    async def _fake(secret, base_url, client=None):
        bases[secret] = base_url
        return {"status": "healthy"}

    monkeypatch.setattr(P.ADAPTERS["openai"], "health_check", _fake)
    out = asyncio.run(engine.POOL.probe_all())
    assert out["probed"] == 2
    assert bases["s1"] == "https://gw.internal/v1"
    assert bases["s2"] == config.HEALTH_CHECK_BASE_URLS["openai"]


# ==========================================================================
# 4. 前端：憑證 modal 供應商下拉接線
# ==========================================================================
def test_provider_select_exists_in_cred_modal():
    html = _html()
    m = re.search(r'<select id="c-provider"[^>]*>(.*?)</select>', html, re.S)
    assert m, "憑證 modal 缺少 id=\"c-provider\" 下拉"
    opts = re.findall(r'<option value="([^"]+)"', m.group(1))
    assert "openai" in opts and "anthropic" in opts


def test_edit_and_clone_populate_provider():
    js = _inline_js(_html())
    assert re.search(r"\$\('#c-provider'\)\.value\s*=\s*k\.provider", js), \
        "editVaultCred / cloneVaultCred 要回填 key 嘅 provider，否則一改就變 openai"


def test_save_paths_read_provider():
    js = _inline_js(_html())
    hits = re.findall(r"const provider\s*=\s*\(\$\('#c-provider'\)\.value", js)
    assert len(hits) >= 2, "測試 + 儲存兩條路徑都要讀 #c-provider"


def test_provider_in_draft_autosave():
    js = _inline_js(_html())
    assert re.search(r"\['c-name','c-provider'", js), \
        "draft autosave 要包 c-provider（否則 refresh 後供應商選擇會冇咗）"


def test_i18n_provider_label_both_langs():
    js = _inline_js(_html())
    # zh + en 兩份 I18N 都要有 lblProvider，否則切語言會顯示 key 名
    assert js.count("lblProvider") >= 2


# ==========================================================================
# 5. DEK Keychain auto-unseal
# ==========================================================================
def test_dek_keychain_roundtrip(fake_keychain):
    dek = b"\x01" * 32
    assert db.save_dek_to_keychain(dek) is True
    assert db.load_dek_from_keychain() == dek
    assert db.remove_dek_from_keychain() is True
    assert db.load_dek_from_keychain() is None


def test_dek_keychain_uses_distinct_service_from_kek(fake_keychain):
    """DEK 條目唔可以覆寫舊 KEK 條目（獨立 service / account）。"""
    db.save_dek_to_keychain(b"\x02" * 32)
    db.save_kek_to_keychain(b"\x03" * 32)
    assert (db._KEYCHAIN_SVC_DEK, db._KEYCHAIN_ACCT_DEK) in fake_keychain.store
    assert (db._KEYCHAIN_SVC, db._KEYCHAIN_ACCT) in fake_keychain.store
    assert len(fake_keychain.store) == 2


def test_dek_keychain_failure_degrades_silently(monkeypatch):
    def _boom(*a, **kw):
        raise FileNotFoundError("security")
    monkeypatch.setattr(db.subprocess, "run", _boom)
    assert db.save_dek_to_keychain(b"\x04" * 32) is False
    assert db.load_dek_from_keychain() is None
    assert db.remove_dek_from_keychain() is False


def test_auto_unlock_prefers_dek_over_kek(fake_keychain):
    """多用戶 migrate 後：DEK 直存有嘢 → 直接用（KEK 派生會 InvalidTag）。"""
    dek = b"\x05" * 32
    db.save_dek_to_keychain(dek)
    db.save_kek_to_keychain(b"\x06" * 32)   # 對唔上嘅 KEK（模擬 migrate 後）
    assert db.auto_unlock() == dek


def test_auto_unlock_falls_back_to_kek_when_no_dek(fake_keychain):
    """向下相容：無 DEK 條目時，舊「KEK 解 meta.enc_dek」路徑仍然要 work。"""
    kek = b"\x08" * 32
    dek = b"\x09" * 32
    enc = crypto.aead_encrypt(dek, kek)          # {"nonce","ct"}
    db.meta_set("enc_dek", enc["ct"])
    db.meta_set("dek_nonce", enc["nonce"])
    db.save_kek_to_keychain(kek)
    assert db.load_dek_from_keychain() is None   # 前置：DEK 路徑冇嘢
    assert db.auto_unlock() == dek


def test_auto_unlock_kek_mismatch_returns_none(fake_keychain):
    """KEK 對唔上（改過密碼但未更新 Keychain）→ None，唔可以 raise。"""
    enc = crypto.aead_encrypt(b"\x0a" * 32, b"\x0b" * 32)
    db.meta_set("enc_dek", enc["ct"])
    db.meta_set("dek_nonce", enc["nonce"])
    db.save_kek_to_keychain(b"\x0c" * 32)        # 錯 KEK
    assert db.auto_unlock() is None


def test_auto_unlock_returns_none_when_keychain_empty(fake_keychain):
    assert db.auto_unlock() is None


# ==========================================================================
# 6. Keychain 隔離 + 開機驗貨（防測試污染用家真 Keychain）
# ==========================================================================
def test_seal_canary_and_verify_dek():
    """#3h：canary 用正確 DEK 解得開；錯 DEK 一定要 raise（呢個係驗貨嘅全部意義）。"""
    dek = crypto.gen_dek()
    db.seal_canary(dek)
    assert db.verify_dek(dek) is True
    with pytest.raises(Exception):
        db.verify_dek(crypto.gen_dek())       # 另一條 DEK → GCM 認證失敗


def test_keychain_cli_blocked_in_tests():
    """conftest 要擋住 `security` CLI —— 否則跑一次 suite 就用測試 DEK 覆寫真 Keychain。"""
    with pytest.raises(FileNotFoundError):
        db.subprocess.run(["security", "find-generic-password", "-s", "x", "-a", "y", "-w"])


def test_startup_rejects_stale_keychain_dek(monkeypatch):
    """Keychain 殘留錯 DEK（被測試寫入 / 換過 DB）→ 開機要當 locked 並清走垃圾條目。

    唔做驗貨嘅後果（實戰 2026-09-07）：vault 顯示 UNLOCKED 但 pool 載唔到
    → /v1/* 全部 503，病徵似「auto-unseal 壞咗」，實際係 DEK 對唔上。
    """
    from fastapi.testclient import TestClient
    from server import main as _m

    removed: dict[str, bool] = {}
    monkeypatch.setattr(db, "is_setup", lambda: True)
    monkeypatch.setattr(db, "auto_unlock", lambda: b"\x00" * 32)
    monkeypatch.setattr(db, "remove_dek_from_keychain", lambda: removed.setdefault("dek", True))
    monkeypatch.setattr(db, "remove_kek_from_keychain", lambda: removed.setdefault("kek", True))
    # 模擬 Keychain DEK 對唔上呢個 vault（canary / credential 都解唔開）
    monkeypatch.setattr(db, "verify_dek", lambda dek: (_ for _ in ()).throw(Exception("InvalidTag")))

    with TestClient(_m.app, base_url="http://127.0.0.1:18317"):
        pass

    assert removed.get("dek") and removed.get("kek"), "冇清走殘留 Keychain 條目"
    assert _m.UNLOCKED["dek"] is None, "錯 DEK 唔可以當解鎖成功"
    assert engine.STATE["vault"] == "LOCKED"


# ==========================================================================
# 7. API 接線：setup/login 存 DEK，lock 清 DEK
# ==========================================================================
ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def test_setup_stores_dek_then_lock_clears_it(fake_keychain):
    """整條 lifecycle：setup 寫 DEK → lock 清 DEK（強制下次手動解鎖）。"""
    from fastapi.testclient import TestClient
    from server.main import app

    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        r = c.post("/api/setup",
                   json={"password": "TestAdmin123", "confirm": "TestAdmin123",
                         "username": "admin"},
                   headers=ORIGIN)
        assert r.status_code == 200, r.text
        tok = r.json()["session"]
        assert db.load_dek_from_keychain() is not None, "setup 要寫 DEK 落 Keychain"

        r2 = c.post("/api/lock", headers={"Authorization": f"Bearer {tok}",
                                          "Origin": ORIGIN["Origin"]})
        assert r2.status_code == 200, r2.text
        assert db.load_dek_from_keychain() is None, "lock 要清 DEK"


def test_login_stores_dek(fake_keychain):
    """login 路徑（第二次開機）同樣要寫 DEK —— 否則 auto-unseal 只喺 setup 嗰次有效。"""
    from fastapi.testclient import TestClient
    from server.main import app

    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        c.post("/api/setup", json={"password": "TestAdmin123", "confirm": "TestAdmin123",
                                   "username": "admin"}, headers=ORIGIN)
        db.remove_dek_from_keychain()

        r = c.post("/api/login", json={"username": "admin", "password": "TestAdmin123"},
                   headers=ORIGIN)
        assert r.status_code == 200, r.text
        assert db.load_dek_from_keychain() is not None

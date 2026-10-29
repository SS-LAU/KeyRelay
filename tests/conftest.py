"""pytest 共用 fixture：用臨時 DB，避免污染真實 data/vault.db。"""
import os
import sys
import tempfile

KEYRELAY_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KEYRELAY_DIR not in sys.path:
    sys.path.insert(0, KEYRELAY_DIR)

import server.config as config

_TMP = tempfile.mkdtemp(prefix="keyvault_test_")
# 真實 vault 嘅位置 —— 喺覆寫之前記低，之後就係「絕對唔准掂」嘅對象。
# 安全閘嘅核心屬性係「永遠唔好寫入用家真實資料」，唔係「必須喺我個 temp 底下」。
_REAL_DATA_DIR = os.path.abspath(config.DATA_DIR)
_REAL_VAULT_PATH = os.path.abspath(config.DB_PATH)
config.DB_PATH = os.path.join(_TMP, "vault.db")

import server.db as db

db.init_db()

import server.proxy.engine as engine

# ---- 安全閘：絕對唔准對真實 vault.db 做任何寫入 --------------------------
# 實戰事故（2026-10-21）：有個 test 用 `importlib.reload(config)` 測 env 覆寫，
# reload 會重執行 config.py，令 `config.DB_PATH` 由臨時路徑重置返真實
# `data/vault.db`。之後 conftest 嘅 autouse `_reset` → clean_state() 就對
# **用家真實 vault.db** 執行 `DELETE FROM credentials / users / vault_meta /
# events / ...` → 7 條真實 credential 一夜清空（靠 raw page 掃描先搶返）。
#
# 教訓：任何測試只要有可能改動 config.DB_PATH（例如 reload），都可能引爆呢個 bug。
# 所以喺最底層加閘：clean_state() 開頭檢查 DB_PATH 仍然係臨時 DB，唔係就直接
# raise —— 寧願測試紅燈，都唔可以靜靜刪咗用家真實資料。
#
# 2026-10-29 修訂：原本個閘寫死「DB_PATH 必須喺 conftest 自己個 _TMP 之下」，
# 但 suite 內有好幾個 test 檔（test_multi_user / test_model_alias_fallback /
# test_wildcard_auto_model / test_cross_provider_fallback）喺 **import 階段**
# 改 `config.DB_PATH` 去自己個 /tmp DB。config 係共享模組 → 呢個污染會令
# 安全閘對成個 suite 失效（實測：442 errors 全部係安全閘開火，repo 完全行唔到 test）。
#
# 而家閘守住真正嘅安全屬性（兩層）：
#   第 1 層（硬）：DB_PATH 唔准落喺真實 vault / 真實 data/ 目錄 —— 呢層先係
#                  防止 2026-10-21 事故嘅重演。
#   第 2 層（軟）：DB_PATH 必須喺某個 temp 目錄之下 —— 捉 reload(config) 之類
#                  令 DB_PATH 指向其他非臨時位置嘅 bug。
# 測試檔可以用自己個 temp DB（會被 clean_state 統一洗乾淨），但唔可以掂真實資料。
def _is_temp_path(path: str) -> bool:
    """path 係咪喺任何一個 temp 根目錄之下？"""
    roots = {
        os.path.abspath(tempfile.gettempdir()),
        "/tmp", "/private/tmp",
        "/var/folders", "/private/var/folders",
        os.path.abspath(_TMP),
    }
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def _assert_temp_db():
    path = os.path.abspath(config.DB_PATH)
    # 第 1 層（硬閘）：真實 vault / 真實 data/ 目錄 —— 絕對唔准。
    if path == _REAL_VAULT_PATH or path.startswith(_REAL_DATA_DIR + os.sep):
        raise RuntimeError(
            f"測試企圖寫入真實 vault（config.DB_PATH={path}）。"
            f"必定係有 code reload 咗 config 模組 → 會清空用家真實 vault.db"
            f"（真實位置 {_REAL_VAULT_PATH}）。"
            "請改用 subprocess 測試 env 覆寫，唔好 reload(config)。")
    # 第 2 層（軟閘）：必須係 temp 路徑。
    if not _is_temp_path(path):
        raise RuntimeError(
            f"測試企圖寫入非臨時 DB（config.DB_PATH={path}）。"
            "只准用 temp 目錄（測試檔可以自己起 temp DB），"
            "唔准指向任何非臨時位置 —— 有 code reload 咗 config 模組 → "
            "會清空用家真實 vault.db。"
            "請改用 subprocess 測試 env 覆寫，唔好 reload(config)。")


# 確保每個 test 前狀態乾淨
def clean_state():
    _assert_temp_db()
    # 統一定回 conftest 自己個臨時 DB。
    # 有 test 檔喺 import 階段改過 config.DB_PATH 去自己個 /tmp DB（共享模組，
    # 會污染全 suite）。呢度喺每次 clean 前拉返 conftest 嘅 temp DB，令
    # 每個 test 之間嘅隔離變得確定 —— 唔靠「邊個檔最後 import」嚟決定用邊個 DB。
    config.DB_PATH = os.path.join(_TMP, "vault.db")
    engine.lock()
    import server.main as _m
    _m.UNLOCKED["dek"] = None
    db.set_proxy_token_hash(None)
    # 清晒 credentials + users + meta + events
    with db._conn() as c:
        c.execute("DELETE FROM credentials")
        c.execute("DELETE FROM users")
        c.execute("DELETE FROM vault_meta")
        c.execute("DELETE FROM revoked_jti")
        c.execute("DELETE FROM events")
        c.execute("DELETE FROM service_tokens")
        c.execute("DELETE FROM webhook_subscribers")
        c.execute("DELETE FROM webhook_events")
        c.execute("DELETE FROM metrics_snapshots")
        c.execute("DELETE FROM metrics_snapshots")
    # Phase 2E：連 in-memory service token map 一齊清，避免跨 test 殘留憑證
    db.reload_service_tokens()
    # 清 jwt in-memory 黑名單（避免跨 test 殘留）
    import server.jwt as _jwt
    _jwt._REVOKED_JTI.clear()
    # Reset metrics
    import server.proxy.metrics as _metrics
    _metrics.metrics.reset()


import pytest

import httpx
from fastapi.testclient import TestClient
from server.main import app


def _mock_transport():
    def handler(request):
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "pong"}}],
                "model": "gpt-4o",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            })
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "pong"}],
                "model": "claude-sonnet-4-0",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            })
        return httpx.Response(404)
    return httpx.MockTransport(handler)


@pytest.fixture
def client(monkeypatch):
    transport = _mock_transport()
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=transport, base_url="http://mock"))
    # base_url 設 127.0.0.1 令 proxy_guard 嘅 loopback 檢查（hostname）過到
    with TestClient(app, base_url="http://127.0.0.1:18317") as c:
        yield c


@pytest.fixture(autouse=True)
def _reset():
    clean_state()
    yield
    clean_state()


@pytest.fixture(autouse=True)
def _no_real_keychain():
    """測試絕對唔可以掂用家真 macOS Keychain（寫入都唔得）。

    實戰教訓（2026-09-07，引入自 #3f）：`/api/setup` 同 `/api/login` 會 call
    `db.save_dek_to_keychain()` / `save_kek_to_keychain()`。跑一次 full suite
    就有幾十個測試行 setup/login → **用測試 DEK 覆寫用家真 Keychain 條目**
    → 重啟後 auto-unseal 攞到錯 DEK → 解唔開真憑證 → `/v1/*` 全部 503
    （病徵似「auto-unseal 壞咗」，實際係被測試污染，極難 debug）。

    做法：凡 `subprocess.run(["security", ...])` 一律 raise FileNotFoundError
    —— db 層三個 keychain function 本身就 catch 呢個 exception 並優雅降級
    （save→False / load→None），即係「當作冇 Keychain」嘅正常分支。
    """
    # 刻意唔用 monkeypatch fixture：autouse fixture 一 request monkeypatch 就會改咗
    # fixture setup/teardown 順序，令 monkeypatch 嘅 undo 排喺 _reset 之後
    # → test_agent_token 嘅 `monkeypatch.setattr(engine, "POOL", _StubPool())`
    #   未及還原，_reset teardown 嘅 engine.lock() 就撞 AttributeError。
    import subprocess as _sp

    _real_run = _sp.run

    def _guard(args, *a, **kw):
        if args and args[0] == "security":
            raise FileNotFoundError("security CLI disabled in tests")
        return _real_run(args, *a, **kw)

    db.subprocess.run = _guard
    try:
        yield
    finally:
        db.subprocess.run = _real_run

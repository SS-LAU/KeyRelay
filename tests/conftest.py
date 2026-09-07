"""pytest 共用 fixture：用臨時 DB，避免污染真實 data/vault.db。"""
import os
import sys
import tempfile

KEYRELAY_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KEYRELAY_DIR not in sys.path:
    sys.path.insert(0, KEYRELAY_DIR)

import server.config as config

_TMP = tempfile.mkdtemp(prefix="keyvault_test_")
config.DB_PATH = os.path.join(_TMP, "vault.db")

import server.db as db

db.init_db()

import server.proxy.engine as engine

# 確保每個 test 前狀態乾淨
def clean_state():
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

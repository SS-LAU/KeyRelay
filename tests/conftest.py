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

# KeyRelay — 30s 排程健康檢查（Phase 2）test
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio
import pytest
from fastapi.testclient import TestClient

from server import config
from server.main import app
from server.proxy import engine, provider as P

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def _make_client():
    return TestClient(app, base_url="http://127.0.0.1:18317")


def _setup_and_login():
    c = _make_client()
    r = c.post(
        "/api/setup",
        json={"password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"},
        headers=ORIGIN,
    )
    assert r.status_code == 200, f"setup failed: {r.status_code} {r.text}"
    tok = r.json()["session"]
    return c, {"Authorization": f"Bearer {tok}", "Origin": ORIGIN["Origin"]}


def test_config_defaults():
    assert config.HEALTH_CHECK_ENABLED is True
    assert config.HEALTH_CHECK_INTERVAL == 30.0
    assert "openai" in config.HEALTH_CHECK_BASE_URLS
    assert "anthropic" in config.HEALTH_CHECK_BASE_URLS
    # google / custom 無固定 endpoint → 跳過（唔探活）
    assert "google" not in config.HEALTH_CHECK_BASE_URLS
    assert "custom" not in config.HEALTH_CHECK_BASE_URLS


def test_probe_all_empty_pool():
    engine.POOL.load([])
    res = asyncio.run(engine.POOL.probe_all())
    assert res == {"probed": 0, "ok": 0, "fail": 0}


def test_probe_all_skips_unknown_provider():
    # custom 唔喺 BASE_URLS → 跳過，唔開 network
    engine.POOL.load([{"id": 9, "name": "c1", "provider": "custom", "secret": "x"}])
    res = asyncio.run(engine.POOL.probe_all())
    assert res == {"probed": 0, "ok": 0, "fail": 0}


def test_probe_all_marks_healthy(monkeypatch):
    async def _fake_healthy(self, secret, base_url, client=None):
        return {"status": "healthy", "status_code": 200}

    monkeypatch.setattr(P.OpenAIAdapter, "health_check", _fake_healthy)
    engine.POOL.load([{"id": 1, "name": "k1", "provider": "openai", "secret": "sk-x"}])
    res = asyncio.run(engine.POOL.probe_all())
    assert res["probed"] == 1 and res["ok"] == 1 and res["fail"] == 0
    k = engine.POOL.get_all_keys()[0]
    assert k.last_probe_ok is True
    assert k.last_probe_at > 0
    # 探活態唔應該污染 traffic 計數
    assert k.success_count == 0 and k.failure_count == 0


def test_probe_all_marks_failing(monkeypatch):
    async def _fake_fail(self, secret, base_url, client=None):
        return {"status": "degraded", "status_code": 401}

    monkeypatch.setattr(P.OpenAIAdapter, "health_check", _fake_fail)
    engine.POOL.load([{"id": 2, "name": "k2", "provider": "openai", "secret": "sk-bad"}])
    res = asyncio.run(engine.POOL.probe_all())
    assert res["probed"] == 1 and res["ok"] == 0 and res["fail"] == 1
    k = engine.POOL.get_all_keys()[0]
    assert k.last_probe_ok is False
    assert k.last_error  # 有 error / 狀態記低


def test_health_endpoint_includes_scheduler_fields():
    c, h = _setup_and_login()
    with c:
        r = c.get("/api/health", headers=h)
        assert r.status_code == 200
        body = r.json()
        assert "last_scheduled_check" in body
        assert "scheduler_running" in body
        assert isinstance(body["last_scheduled_check"], (int, float))
        assert isinstance(body["scheduler_running"], bool)
        assert isinstance(body["keys"], list)

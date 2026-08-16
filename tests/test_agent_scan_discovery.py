"""Phase 2.5：自動掃描擴展（定時刷新 agent 狀態 + best-effort 發現 model）"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from server import config, db
from server.main import app, run_agent_scan_once, _agent_scan_loop

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def _setup_admin(client):
    r = client.post(
        "/api/setup",
        json={"password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"},
        headers=ORIGIN,
    )
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['session']}", "Origin": ORIGIN["Origin"]}


def test_agent_scan_config_defaults():
    assert config.AGENT_SCAN_ENABLED is True
    assert config.AGENT_SCAN_INTERVAL == 60.0


def test_run_agent_scan_once_discovers(monkeypatch):
    client = TestClient(app)
    h = _setup_admin(client)
    monkeypatch.setattr("server.main._probe_agent",
                        lambda a: {"status": "connected", "latency_ms": 5.0, "detail": "ok"})
    monkeypatch.setattr("server.main._discover_agent_models",
                        lambda base: ["gpt-4o", "gpt-4o-mini"])
    r = client.post("/api/agents",
                    json={"name": "A1", "type": "codex", "api_base_url": "http://127.0.0.1:9999"},
                    headers=h)
    assert r.status_code == 200
    aid = r.json()["id"]

    out = run_agent_scan_once()
    ag = next(x for x in out["agents"] if x["id"] == aid)
    assert ag["status"] == "connected"
    assert ag["discovered_models"] == ["gpt-4o", "gpt-4o-mini"]

    # DB 持久化（list_agents 返 JSON string）
    row = db.get_agent(aid)
    assert json.loads(row["discovered_models"]) == ["gpt-4o", "gpt-4o-mini"]


def test_run_agent_scan_misconfigured_no_discovery(monkeypatch):
    client = TestClient(app)
    h = _setup_admin(client)
    monkeypatch.setattr("server.main._probe_agent",
                        lambda a: {"status": "misconfigured", "latency_ms": None, "detail": "no url"})
    monkeypatch.setattr("server.main._discover_agent_models", lambda base: [])
    r = client.post("/api/agents",
                    json={"name": "A2", "type": "custom", "api_base_url": ""},
                    headers=h)
    aid = r.json()["id"]
    run_agent_scan_once()
    row = db.get_agent(aid)
    # misconfigured → 唔試發現；discovered_models 保持默認 []
    assert json.loads(row["discovered_models"]) == []


def test_agent_scan_loop_advances(monkeypatch):
    monkeypatch.setattr(config, "AGENT_SCAN_INTERVAL", 0.01)
    monkeypatch.setattr("server.main._probe_agent",
                        lambda a: {"status": "connected", "latency_ms": 1.0, "detail": "ok"})
    monkeypatch.setattr("server.main._discover_agent_models", lambda base: [])
    import server.main as _m

    async def _run():
        task = asyncio.create_task(_m._agent_scan_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())
    assert _m._last_agent_scan > 0

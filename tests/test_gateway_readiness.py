"""B5 #2 · Gateway 三態 + per-provider readiness（/api/health）。

背景：`DASHBOARD_DESIGN_SPEC.md` #2 要「改三態：operational / degraded / down
+ per-provider readiness」，取代原本單一 `proxy_ready` 布林——
布林會隱藏「部分降級但仍服務」呢個真實狀態。

三態定義（前後端同一套）：
  down        → proxy 未就緒（vault locked / pool 空 / 無 proxy token）
                或 provider 底下無任何 healthy key
  degraded    → proxy 就緒但有 key 非 healthy（部分降級仍服務）
  operational → proxy 就緒且全部 key healthy

Key health 係 derived（見 `keypool.Key.health_state`）：
  disabled → DISABLED；cooldown → RATE_LIMITED；無流量 → UNKNOWN；
  有 failure_count → DEGRADED；否則 → HEALTHY。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient

from server import db
from server.main import _gateway_state, _provider_readiness, app
from server.proxy import engine

ORIGIN = {"Origin": "http://127.0.0.1:18317"}

VALID_STATES = ("operational", "degraded", "down")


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


def _unlock_with_pool(keys):
    """令 proxy_ready() 為 True：vault UNLOCKED + pool 載咗 + 有 proxy token。"""
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    db.set_proxy_token_hash("x")
    engine.POOL.load(keys)


# ------------------------------------------------------------ _gateway_state（unit）

def test_gateway_state_down_when_proxy_not_ready():
    assert _gateway_state(False, [{"health": "healthy"}]) == "down"


def test_gateway_state_operational_when_all_healthy():
    hs = [{"health": "healthy"}, {"health": "healthy"}]
    assert _gateway_state(True, hs) == "operational"


def test_gateway_state_degraded_when_any_key_not_healthy():
    hs = [{"health": "healthy"}, {"health": "degraded"}]
    assert _gateway_state(True, hs) == "degraded"
    # disabled / rate_limited / unknown 全部算非 healthy
    for h in ("disabled", "rate_limited", "unknown"):
        assert _gateway_state(True, [{"health": "healthy"}, {"health": h}]) == "degraded"


def test_gateway_state_operational_on_empty_pool():
    """proxy 就緒但 pool 空 → 無非 healthy key → operational（唔好誤報 degraded）。"""
    assert _gateway_state(True, []) == "operational"


# ------------------------------------------------------------ _provider_readiness（unit）

def test_provider_readiness_operational_when_all_healthy():
    hs = [
        {"provider": "openai", "name": "a", "health": "healthy"},
        {"provider": "openai", "name": "b", "health": "healthy"},
    ]
    out = _provider_readiness(hs)
    assert len(out) == 1
    assert out[0]["provider"] == "openai"
    assert out[0]["total"] == 2 and out[0]["healthy"] == 2
    assert out[0]["state"] == "operational"
    assert out[0]["unhealthy"] == []


def test_provider_readiness_degraded_on_mixed():
    hs = [
        {"provider": "openai", "name": "ok", "health": "healthy"},
        {"provider": "openai", "name": "bad", "health": "degraded"},
    ]
    out = _provider_readiness(hs)
    assert out[0]["state"] == "degraded"
    assert out[0]["healthy"] == 1 and out[0]["total"] == 2
    assert out[0]["unhealthy"] == ["bad"]


def test_provider_readiness_down_when_no_healthy_key():
    hs = [
        {"provider": "google", "name": "g1", "health": "disabled"},
        {"provider": "google", "name": "g2", "health": "unknown"},
    ]
    out = _provider_readiness(hs)
    assert out[0]["state"] == "down"
    assert out[0]["healthy"] == 0
    assert sorted(out[0]["unhealthy"]) == ["g1", "g2"]


def test_provider_readiness_levels_breakdown():
    hs = [
        {"provider": "openai", "name": "a", "health": "healthy"},
        {"provider": "openai", "name": "b", "health": "degraded"},
        {"provider": "openai", "name": "c", "health": "degraded"},
    ]
    out = _provider_readiness(hs)
    assert out[0]["levels"] == {"healthy": 1, "degraded": 2}


def test_provider_readiness_sorts_worst_first():
    hs = [
        {"provider": "anthropic", "name": "ok", "health": "healthy"},
        {"provider": "openai", "name": "mix", "health": "degraded"},
        {"provider": "google", "name": "dead", "health": "disabled"},
        {"provider": "openai", "name": "ok2", "health": "healthy"},
    ]
    out = _provider_readiness(hs)
    assert [p["provider"] for p in out] == ["google", "openai", "anthropic"]
    assert [p["state"] for p in out] == ["down", "degraded", "operational"]


def test_provider_readiness_empty_and_missing_provider():
    assert _provider_readiness([]) == []
    assert _provider_readiness(None) == []
    out = _provider_readiness([{"name": "x", "health": "healthy"}])
    assert out[0]["provider"] == "unknown"


# ------------------------------------------------------------ /api/health 整合

def test_health_endpoint_exposes_gateway_state_and_providers():
    c, h = _setup_and_login()
    with c:
        r = c.get("/api/health", headers=h)
        assert r.status_code == 200
        body = r.json()
        assert "gateway_state" in body
        assert "providers" in body
        assert body["gateway_state"] in VALID_STATES
        assert isinstance(body["providers"], list)


def test_health_endpoint_three_state_end_to_end():
    """真 pool + unlocked → 三態同 per-provider readiness 全部啱。

    openai: 1 healthy + 1 degraded → degraded
    anthropic: 1 healthy          → operational
    google: 1 disabled            → down
    gateway: proxy_ready + 有非 healthy → degraded
    """
    c, h = _setup_and_login()
    with c:
        # 注意：要喺入咗 context 之後先 load pool——
        # TestClient 入 context 會跑 lifespan startup，當中 refresh_pool() 會由 DB
        # 重載 pool，喺之前 load 嘅 key 會被清空（proxy_ready 因而變 False）。
        _unlock_with_pool([
            {"id": 1, "name": "openai-ok", "provider": "openai", "secret": "sk-a", "success_count": 5},
            {"id": 2, "name": "openai-bad", "provider": "openai", "secret": "sk-b", "failure_count": 2},
            {"id": 3, "name": "anth-ok", "provider": "anthropic", "secret": "sk-c", "success_count": 3},
            {"id": 4, "name": "gem-dead", "provider": "google", "secret": "sk-d", "enabled": False},
        ])
        body = c.get("/api/health", headers=h).json()
    assert body["proxy_ready"] is True
    assert body["gateway_state"] == "degraded"
    provs = {p["provider"]: p for p in body["providers"]}
    assert set(provs) == {"openai", "anthropic", "google"}
    assert provs["openai"]["state"] == "degraded"
    assert provs["openai"]["healthy"] == 1 and provs["openai"]["total"] == 2
    assert provs["anthropic"]["state"] == "operational"
    assert provs["google"]["state"] == "down"
    # 最嚴重行先
    assert [p["state"] for p in body["providers"]] == ["down", "degraded", "operational"]


def test_health_endpoint_gateway_down_when_locked():
    """vault locked（conftest clean_state 預設）→ proxy_ready False → gateway down。"""
    c, h = _setup_and_login()
    engine.POOL.load([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "sk-a", "success_count": 1},
    ])
    engine.STATE["vault"] = "LOCKED"
    engine.STATE["pool_loaded"] = False
    db.set_proxy_token_hash(None)
    with c:
        body = c.get("/api/health", headers=h).json()
    assert body["proxy_ready"] is False
    assert body["gateway_state"] == "down"


def test_health_endpoint_all_healthy_is_operational():
    c, h = _setup_and_login()
    with c:
        # 同上：pool 要喺 lifespan startup（refresh_pool）之後先 load
        _unlock_with_pool([
            {"id": 1, "name": "a", "provider": "openai", "secret": "sk-a", "success_count": 2},
            {"id": 2, "name": "b", "provider": "anthropic", "secret": "sk-b", "success_count": 2},
        ])
        body = c.get("/api/health", headers=h).json()
    assert body["gateway_state"] == "operational"
    assert all(p["state"] == "operational" for p in body["providers"])

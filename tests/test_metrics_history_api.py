"""Phase 3.2: metrics history API integration tests."""
import pytest
from server import db

ORIGIN = "http://127.0.0.1:18317"


def _setup(client):
    """Setup vault + admin user, return session token."""
    resp = client.post("/api/setup", json={
        "password": "TestPassword123!",
        "confirm": "TestPassword123!"
    }, headers={"Origin": "http://127.0.0.1:18317"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth_headers(setup_json):
    return {
        "X-Session-Token": setup_json["session"],
        "X-CSRF-Token": setup_json["csrf"],
        "Origin": ORIGIN,
    }


def _clean_snapshots():
    with db._conn() as c:
        c.execute("DELETE FROM metrics_snapshots")


def test_get_metrics_history_endpoint_returns_data(client, _reset):
    """GET /api/metrics/history 返回已存储的 snapshot 数据."""
    db.init_db()
    _clean_snapshots()
    
    setup = _setup(client)
    h = _auth_headers(setup)
    
    # 写入一条测试数据
    snap = {
        "total_requests": 50,
        "success_count": 45,
        "failure_count": 5,
        "tokens": {"prompt": 200, "completion": 100, "total": 300, "requests_with_tokens": 30},
        "cost_usd": 0.0005,
        "latency_ms": {"avg": 150.0, "p50": 120.0, "p95": 300.0, "p99": 450.0, "histogram": {}},
        "by_key": {},
        "by_provider": {},
    }
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).isoformat()
    db.write_snapshot(bucket="hourly", ts_iso=ts, snap=snap)
    
    # 调用 API
    resp = client.get("/api/metrics/history?window=7d&granularity=hourly", headers=h)
    assert resp.status_code == 200
    data = resp.json()
    assert data["window"] == "7d"
    assert data["granularity"] == "hourly"
    assert len(data["data"]) == 1
    assert data["data"][0]["total_requests"] == 50
    assert data["data"][0]["cost_usd"] == 0.0005


def test_get_metrics_history_invalid_granularity(client, _reset):
    """GET /api/metrics/history 传入无效 granularity 返回 400."""
    setup = _setup(client)
    h = _auth_headers(setup)
    
    resp = client.get("/api/metrics/history?window=7d&granularity=weekly", headers=h)
    assert resp.status_code == 400
    assert "granularity" in resp.json()["detail"]


def test_get_metrics_history_invalid_window(client, _reset):
    """GET /api/metrics/history 传入无效 window 返回 400."""
    setup = _setup(client)
    h = _auth_headers(setup)
    
    resp = client.get("/api/metrics/history?window=60d&granularity=daily", headers=h)
    assert resp.status_code == 400
    assert "window" in resp.json()["detail"]


def test_post_metrics_snapshot_manual_trigger(client, _reset):
    """POST /api/metrics/snapshot 手动触发 snapshot."""
    setup = _setup(client)
    h = _auth_headers(setup)
    
    resp = client.post("/api/metrics/snapshot", headers=h)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_get_metrics_history_requires_auth(client, _reset):
    """未认证调用 /api/metrics/history 应返回 401 或 403."""
    resp = client.get("/api/metrics/history?window=7d&granularity=hourly")
    assert resp.status_code in (401, 403)


def test_metrics_history_empty_when_no_data(client, _reset):
    """无 snapshot 数据时返回空列表."""
    db.init_db()
    _clean_snapshots()
    
    setup = _setup(client)
    h = _auth_headers(setup)
    
    resp = client.get("/api/metrics/history?window=7d&granularity=hourly", headers=h)
    assert resp.status_code == 200
    data = resp.json()
    assert data["data"] == []
    assert len(data["data"]) == 0

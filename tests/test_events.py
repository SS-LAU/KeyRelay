"""Phase 3：events 时间线测试"""
import os
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import config, db
from server.proxy import activitylog as actlog
from server.main import app

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def _setup_admin(client: TestClient):
    r = client.post("/api/setup", json={
        "password": "TestAdmin123",
        "confirm": "TestAdmin123",
        "username": "admin",
    }, headers=ORIGIN)
    assert r.status_code == 200
    tok = r.json()["session"]
    return {"Authorization": f"Bearer {tok}", "Origin": ORIGIN["Origin"]}


@pytest.fixture
def admin_headers(client):
    return _setup_admin(client)


def test_events_table_created(admin_headers):
    """events 表已创建"""
    with db._conn() as c:
        exists = c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='events'"
        ).fetchone()
    assert exists is not None, "events table should exist"


def test_list_events_empty(admin_headers):
    """空库时返回空列表"""
    client = TestClient(app)
    r = client.get("/api/events", headers=admin_headers)
    assert r.status_code == 200
    assert r.json()["events"] == []


def test_append_and_list_events():
    """直接调用 db.append_event + list_events"""
    orig = config.DB_PATH
    tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmpdb.close()
    try:
        config.DB_PATH = tmpdb.name
        db.init_db()
        # 写几条事件
        ts1 = time.time()
        db.append_event(ts1, "request_success", key_id=1, provider="openai", model="gpt-4o")
        ts2 = time.time()
        db.append_event(ts2, "request_failure", key_id=1, provider="openai", status=429, category="rate_limit")
        ts3 = time.time()
        db.append_event(ts3, "key_selected", provider="anthropic", model="claude-sonnet-4-0")

        # 查询
        events = db.list_events()
        assert len(events) == 3
        # 按 ts 降序
        assert events[0]["ts"] >= events[1]["ts"] >= events[2]["ts"]
        assert events[0]["event"] == "key_selected"
        assert events[1]["event"] == "request_failure"
        assert events[2]["event"] == "request_success"

        # 过滤
        ev = db.list_events(event_type="request_success")
        assert len(ev) == 1
        assert ev[0]["provider"] == "openai"

        ev = db.list_events(provider="anthropic")
        assert len(ev) == 1
        assert ev[0]["event"] == "key_selected"

        # limit/offset
        ev = db.list_events(limit=2, offset=1)
        assert len(ev) == 2

        # ring buffer: 插入 1001 条，应只保留最后 1000 条
        for i in range(1000):
            db.append_event(time.time(), f"batch_{i}", key_id=2)
        all_ev = db.list_events(limit=2000)
        assert len(all_ev) <= 1000
    finally:
        config.DB_PATH = orig
        os.unlink(tmpdb.name)


def test_activitylog_capture_not_auto_flushed():
    """activitylog capture 唔會被 append_event 自動清空（隔離 logging 測試）"""
    orig = config.DB_PATH
    tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmpdb.close()
    try:
        config.DB_PATH = tmpdb.name
        db.init_db()
        captures = actlog.activity.enable_capture()
        try:
            actlog.activity.record("test_event", key_id=1, provider="openai")
            # 寫入 events
            db.append_event(time.time(), "direct_insert", key_id=2, provider="anthropic")
            # capture 不應被清空
            assert len(actlog.activity.records()) == 1
            assert actlog.activity.records()[0]["event"] == "test_event"
        finally:
            actlog.activity.disable_capture()

        events = db.list_events()
        assert len(events) >= 1
        assert any(e["event"] == "direct_insert" for e in events)
    finally:
        config.DB_PATH = orig
        os.unlink(tmpdb.name)


def test_events_api_with_proxy_activity(client):
    """直接写 events 后用 API 查询"""
    s = client.post("/api/setup", json={
        "password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"
    }, headers=ORIGIN).json()
    hdrs = {**ORIGIN, "Authorization": f"Bearer {s['session']}"}

    # 直接调用 db.append_event（模拟 _log 写入）
    import time
    db.append_event(time.time(), "request_success", key_id=1, provider="openai", model="gpt-4o")
    db.append_event(time.time(), "request_failure", key_id=1, provider="openai", status=429, category="rate_limit")

    # 查询 events
    r2 = client.get("/api/events", headers=hdrs)
    assert r2.status_code == 200
    events = r2.json()["events"]
    assert len(events) >= 2, "should have at least 2 events"
    assert any(e["event"] == "request_success" for e in events)
    assert any(e["event"] == "request_failure" for e in events)


def test_events_filtered_by_type(client):
    """按 event type 过滤"""
    s = client.post("/api/setup", json={
        "password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"
    }, headers=ORIGIN).json()
    hdrs = {**ORIGIN, "Authorization": f"Bearer {s['session']}"}

    r = client.get("/api/events?type=request_success", headers=hdrs)
    assert r.status_code == 200
    events = r.json()["events"]
    # 要么全匹配 type，要么为空
    assert all(e["event"] == "request_success" for e in events) or len(events) == 0


def test_events_api_auth_required(client):
    """events endpoint 需要 auth（same-origin 無 token → 401，cross-origin 無 token → 403）"""
    # 無 Origin（browser same-origin）→ origin_guard 放過，_auth 檢唔到 JWT → 401
    r = client.get("/api/events")
    assert r.status_code == 401

    # 有 Origin（夾）但無 token → origin_guard 放過，_auth 檢唔到 JWT → 401
    r = client.get("/api/events", headers={"Origin": "http://127.0.0.1:18317"})
    assert r.status_code == 401

    # cross-origin（唔夾）無 token → origin_guard 403
    r = client.get("/api/events", headers={"Origin": "http://evil.com"})
    assert r.status_code == 403

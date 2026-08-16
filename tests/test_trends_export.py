# KeyRelay — trends + export endpoint tests (Phase 3)
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient
from server import config, db
from server.main import app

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


@pytest.fixture
def authed():
    c, h = _setup_and_login()
    return c, h


def test_trends_auth_required():
    c = _make_client()
    r = c.get("/api/trends?window=24h", headers=ORIGIN)
    assert r.status_code in (401, 403)


def test_trends_empty(authed):
    c, h = authed
    r = c.get("/api/trends?window=24h", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert "window" in body
    assert "series" in body
    assert body["window"] == "24h"
    assert isinstance(body["series"], list)
    # empty events table → empty series
    assert len(body["series"]) == 0


def test_trends_with_events(authed):
    c, h = authed
    import time as _t
    now = _t.time()
    db.append_event(ts=now, event="proxy.request", key_id=1, provider="openai", model="gpt-4", status=200, category="llm")
    db.append_event(ts=now, event="proxy.request", key_id=1, provider="openai", model="gpt-4", status=200, category="llm")
    r = c.get("/api/trends?window=30d", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert len(body["series"]) >= 1
    # provider/model/status grouping
    row = next((x for x in body["series"] if x.get("provider") == "openai" and x.get("model") == "gpt-4" and x.get("status") == 200), None)
    assert row is not None
    assert row["cnt"] == 2


def test_trends_window_7d(authed):
    c, h = authed
    r = c.get("/api/trends?window=7d", headers=h)
    assert r.status_code == 200
    assert r.json()["window"] == "7d"


def test_trends_chart_present(authed):
    c, h = authed
    import time as _t
    now = _t.time()
    db.append_event(ts=now, event="proxy.request", key_id=1, provider="openai", model="gpt-4", status=200, category="llm")
    r = c.get("/api/trends?window=30d", headers=h)
    body = r.json()
    assert "chart" in body
    assert isinstance(body["chart"], list)
    ch = next((x for x in body["chart"] if x["provider"] == "openai"), None)
    assert ch is not None
    assert len(ch["points"]) >= 1
    assert all("t" in p and "count" in p for p in ch["points"])


def test_export_events_csv(authed):
    c, h = authed
    r = c.get("/api/export?type=events&format=csv", headers=h)
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("text/csv")
    assert "id,ts" in r.text


def test_export_metrics_csv(authed):
    c, h = authed
    r = c.get("/api/export?type=metrics&format=csv", headers=h)
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("text/csv")


def test_export_bad_type(authed):
    c, h = authed
    r = c.get("/api/export?type=foo&format=csv", headers=h)
    assert r.status_code == 400


def test_export_bad_format(authed):
    c, h = authed
    r = c.get("/api/export?type=events&format=xlsx", headers=h)
    assert r.status_code == 400


def test_export_buttons_use_authed_fetch_not_raw_anchor():
    """Regression: live mode export 唔可以係 raw <a href> 漏 auth header 而 403。
    static/index.html 應改用 data-export 掣 + downloadExport()（帶 SESSION_TOKEN）。"""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    # 唔可以再有直接打 /api/export 嘅 raw anchor（live mode 會 403）
    assert 'href="/api/export' not in html, "raw export anchor 會喺 live mode 漏 auth"
    # 新做法：data-export 掣 + downloadExport() 帶 SESSION_TOKEN
    assert 'data-export="events"' in html
    assert 'data-export="metrics"' in html
    assert "function downloadExport" in html
    assert "Bearer '+SESSION_TOKEN" in html
    # downloadExport 必須帶 Origin header（同 api() 一致），否則 origin_guard 403
    assert "Origin':'http://127.0.0.1:18317" in html
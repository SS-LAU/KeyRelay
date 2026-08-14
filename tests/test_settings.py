"""Phase 3：settings API 測試"""
import pytest
from fastapi.testclient import TestClient

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import config, db
from server.main import app

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


def _setup_admin(client):
    r = client.post(
        "/api/setup",
        json={"password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"},
        headers=ORIGIN,
    )
    assert r.status_code == 200
    tok = r.json()["session"]
    return {"Authorization": f"Bearer {tok}", "Origin": ORIGIN["Origin"]}


@pytest.fixture
def admin_headers(client):
    return _setup_admin(client)


def test_get_settings_default(admin_headers):
    """預設 idle_timeout_minutes = 15"""
    client = TestClient(app)
    r = client.get("/api/settings", headers=admin_headers)
    assert r.status_code == 200
    data = r.json()
    assert "idle_timeout_minutes" in data
    assert data["idle_timeout_minutes"] == 15  # default


def test_patch_settings_updates(admin_headers):
    """PATCH 可更新 idle timeout（5-60 範圍）"""
    client = TestClient(app)
    h = admin_headers
    # 改到 30 min
    r = client.patch("/api/settings", json={"idle_timeout_minutes": 30}, headers=h)
    assert r.status_code == 200
    data = r.json()
    assert data["idle_timeout_minutes"] == 30
    # 再改回 15
    r2 = client.patch("/api/settings", json={"idle_timeout_minutes": 15}, headers=h)
    assert r2.status_code == 200
    assert r2.json()["idle_timeout_minutes"] == 15


def test_patch_settings_rejects_out_of_range(admin_headers):
    """低於 5 或高於 60 應 400"""
    client = TestClient(app)
    h = admin_headers
    r = client.patch("/api/settings", json={"idle_timeout_minutes": 4}, headers=h)
    assert r.status_code == 400
    r = client.patch("/api/settings", json={"idle_timeout_minutes": 61}, headers=h)
    assert r.status_code == 400


def test_settings_requires_auth():
    """未帶 token 應 401/403"""
    client = TestClient(app)
    r = client.get("/api/settings")
    assert r.status_code in (401, 403)


def test_patch_settings_admin_only(client):
    """viewer 唔可以 PATCH settings"""
    s = client.post(
        "/api/setup",
        json={"password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"},
        headers=ORIGIN,
    ).json()
    hdrs = {**ORIGIN, "Authorization": f"Bearer {s['session']}"}
    # 建 viewer
    client.post(
        "/api/users",
        json={"username": "bob", "password": "ViewerPass1", "role": "viewer"},
        headers=hdrs,
    )
    bob_login = client.post(
        "/api/login",
        json={"username": "bob", "password": "ViewerPass1"},
        headers=ORIGIN,
    )
    assert bob_login.status_code == 200
    btok = bob_login.json()["session"]
    bhdrs = {**ORIGIN, "Authorization": f"Bearer {btok}"}
    # viewer 嘗試改 settings → 403
    r = client.patch("/api/settings", json={"idle_timeout_minutes": 30}, headers=bhdrs)
    assert r.status_code == 403

# KeyRelay — search endpoint tests (Phase 3)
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
    return c, {
        "Authorization": f"Bearer {tok}",
        "Origin": ORIGIN["Origin"],
    }


@pytest.fixture
def authed():
    c, h = _setup_and_login()
    return c, h


def test_search_auth_required():
    c = _make_client()
    r = c.get("/api/search?q=x", headers=ORIGIN)
    assert r.status_code in (401, 403)


def test_search_empty_q(authed):
    c, h = authed
    r = c.get("/api/search?q=&type=all&limit=20&offset=0", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert "total" in body and "items" in body


def test_search_type_credential(authed):
    c, h = authed
    db.add_cred(
        dek=b"0" * 32,
        name="alpha-key",
        category="llm",
        tags=["prod"],
        secret="test-cred-alpha",
        expiry="2099-01-01",
        provider="openai",
    )
    r = c.get("/api/search?type=credential&limit=50", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1
    assert all(i["src"] == "credential" for i in body["items"])
    titles = [i["title"] for i in body["items"]]
    assert "alpha-key" in titles


def test_search_type_agent(authed):
    c, h = authed
    db.add_agent(name="codex", type_="opencode")
    db.add_agent(name="claude", type_="claude_code")
    r = c.get("/api/search?type=agent&limit=50", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 2
    assert all(i["src"] == "agent" for i in body["items"])
    names = [i["title"] for i in body["items"]]
    assert "codex" in names and "claude" in names


def test_search_type_event(authed):
    c, h = authed
    db.append_event(ts=1000.0, event="user.login", status=200, category="auth")
    r = c.get("/api/search?type=event&limit=50", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 1
    assert all(i["src"] == "event" for i in body["items"])


def test_search_text_match(authed):
    c, h = authed
    db.add_cred(
        dek=b"0" * 32,
        name="gpt-4-prod",
        category="llm",
        tags=["prod", "chat"],
        secret="test-cred-gpt4",
        expiry="2099-01-01",
        provider="openai",
    )
    r = c.get("/api/search?q=gpt&limit=50", headers=h)
    assert r.status_code == 200
    body = r.json()
    titles = [i["title"] for i in body["items"]]
    assert "gpt-4-prod" in titles
    assert not any("claude" in (i.get("title", "")).lower() for i in body["items"])


def test_search_pagination(authed):
    c, h = authed
    for i in range(7):
        db.add_cred(
            dek=b"0" * 32,
            name=f"key-{i:02d}",
            category="llm",
            tags=[],
            secret=f"test-key-{i}",
            expiry="2099-01-01",
        )
    r = c.get("/api/search?q=&limit=3&offset=2", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert len(body["items"]) <= 3
    assert body["total"] >= 7


def test_search_unknown_type(authed):
    c, h = authed
    r = c.get("/api/search?type=bogus&limit=20", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert "total" in body and "items" in body
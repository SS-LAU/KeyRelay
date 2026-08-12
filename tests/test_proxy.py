"""Milestone A 整合測試：Token lifecycle / 401-before-503 / lock / routes / models / no-plaintext。

用 FastAPI TestClient + httpx MockTransport 模擬 upstream，全程唔接真 OpenAI/Anthropic。
"""
from server import db, config, crypto
from server.proxy import engine


ORIGIN = config.EXPECTED_ORIGIN


def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(setup_json):
    return {"X-Session-Token": setup_json["session"],
            "X-CSRF-Token": setup_json["csrf"],
            "Origin": ORIGIN}


def _add_key(client, setup_json, provider="openai", models=None):
    r = client.post("/api/vault",
                    json={"name": f"{provider}-key", "secret": f"sk-{provider}-123",
                          "provider": provider, "models": models or ["gpt-4o"]},
                    headers=_admin_headers(setup_json))
    assert r.status_code == 200, r.text


# ---------------- A1 Token lifecycle ----------------
def test_proxy_token_shown_once_and_hash_stored(client):
    s = _setup(client)
    assert "proxy_token" in s
    tok = s["proxy_token"]
    assert len(bytes.fromhex(tok)) == 32  # 32 bytes hex
    stored = db.get_proxy_token_hash()
    assert stored is not None
    assert stored != tok                       # 唔存 plaintext
    assert stored == crypto.hash_proxy_token(tok)  # 只存 SHA-256 hash


def test_proxy_token_not_persisted_plaintext(client):
    s = _setup(client)
    tok = s["proxy_token"]
    # 掃 DB 嘅 meta，確認 plaintext 唔見
    with db._conn() as c:
        rows = c.execute("SELECT value FROM vault_meta").fetchall()
    flat = " ".join(r["value"] for r in rows)
    assert tok not in flat


def test_proxy_token_rotation(client):
    s = _setup(client)
    old = s["proxy_token"]
    # rotate（需 admin session）
    r = client.post("/api/proxy-token/rotate", headers=_admin_headers(s))
    assert r.status_code == 200
    new = r.json()["proxy_token"]
    assert new != old
    # 舊 token 即刻失效
    assert not engine.verify_proxy_token(old)
    # 新 token 有效
    assert engine.verify_proxy_token(new)


# ---------------- A2 Auth ordering（401 必先於 503）----------------
def test_auth_matrix(client):
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    good = s["proxy_token"]

    # READY + valid → 200
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": f"Bearer {good}"})
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "pong"

    # missing token → 401（無論 vault 狀態）
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 401

    # wrong token → 401（唔可以 503，避免洩漏 LOCK 狀態）
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": "Bearer deadbeef"})
    assert r.status_code == 401

    # LOCKED + valid token → 503
    r = client.post("/api/lock", headers=_admin_headers(s))
    assert r.status_code == 200
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": f"Bearer {good}"})
    assert r.status_code == 503

    # LOCKED + wrong token → 仍然 401（先 auth 後 state）
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": "Bearer deadbeef"})
    assert r.status_code == 401


# ---------------- A4 / A5 routes + mock upstream ----------------
def test_openai_route(client):
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": f"Bearer {s['proxy_token']}"})
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["content"] == "pong"


def test_anthropic_route(client):
    s = _setup(client)
    _add_key(client, s, "anthropic", ["claude-sonnet-4-0"])
    r = client.post("/v1/messages",
                    json={"model": "claude-sonnet-4-0", "system": "x",
                          "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10},
                    headers={"Authorization": f"Bearer {s['proxy_token']}"})
    assert r.status_code == 200, r.text
    assert r.json()["content"][0]["text"] == "pong"


def test_proxy_ready_invariant_no_key(client):
    # setup 但 0 key → 唔係 503（因為仲未 READY），而係 proxy not ready（valid token 都 503，因為未 proxy_ready）
    s = _setup(client)
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": f"Bearer {s['proxy_token']}"})
    # 0 key → proxy_ready() False → 503（UI 會顯示「no active provider keys」）
    assert r.status_code == 503


# ---------------- /v1/models（configured mapping only）----------------
def test_models_endpoint(client):
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o", "gpt-5"])
    _add_key(client, s, "anthropic", ["claude-sonnet-4-0"])
    r = client.get("/v1/models", headers={"Authorization": f"Bearer {s['proxy_token']}"})
    assert r.status_code == 200
    ids = {m["id"] for m in r.json()["data"]}
    assert {"gpt-4o", "gpt-5", "claude-sonnet-4-0"} <= ids
    # provider 標註存在
    assert any(m["provider"] == "anthropic" for m in r.json()["data"])


# ---------------- A6 lock clears pool ----------------
def test_lock_clears_keypool_state(client):
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    assert engine.proxy_ready() is True
    client.post("/api/lock", headers=_admin_headers(s))
    # 明文清走、狀態 LOCKED
    assert engine.POOL.is_empty()
    assert engine.STATE["vault"] == "LOCKED"
    assert engine.proxy_ready() is False

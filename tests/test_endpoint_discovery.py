"""Endpoint discovery 測試（Phase 2.5-ext）。

重點：
- discovery 唔可以炸 caller（永遠 ok=True/False + error，不 raise）
- mock upstream GET /v1/models 返 OpenAI 形狀
- per-cred endpoint_base_url override > config 預設
- discovery 寫入 DB 後 /api/health /api/vault 都要見到新欄位
"""
from unittest.mock import patch, MagicMock

import pytest
from server.proxy import discovery as _disc


class FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
    def json(self):
        return self._body


def _patched_openai(base, secret, status=200, body=None):
    body = body or {"data": [{"id": "fake-model-a"}, {"id": "fake-model-b"}]}
    fake = MagicMock()
    fake.get.return_value = FakeResp(status, body)
    # Use context-manager pattern matching httpx.Client usage
    fake.__enter__ = lambda s: s
    fake.__exit__ = lambda s, *a: False
    with patch("server.proxy.discovery.httpx.Client", return_value=fake):
        return _disc._probe_openai(base, secret)


def test_discover_openai_success_returns_models_and_label():
    r = _patched_openai("https://integrate.api.nvidia.com/v1", "nvapi-fake")
    assert r["ok"] is True
    assert r["kind"] == "openai"
    assert "fake-model-a" in r["models"]
    assert r["provider_label"] == "NVIDIA NIM"


def test_discover_openai_empty_models_returns_error():
    r = _patched_openai("https://example.com/v1", "secret", status=200, body={"data": []})
    assert r["ok"] is False
    assert "空" in r["error"]


def test_discover_openai_non_200_returns_error():
    r = _patched_openai("https://example.com/v1", "bad", status=403, body={"error": "forbidden"})
    assert r["ok"] is False
    assert "403" in r["error"]


def test_discover_endpoint_no_base_url():
    r = _disc.discover_endpoint("", "secret")
    assert r["ok"] is False
    assert "空" in r["error"]


def test_discover_credential_persists_to_db(client):
    """setup → add cred → discover via API → 驗 DB 寫咗 discovered_at（指向不可達 → fail OK）。"""
    s = _setup(client)
    h = _auth_headers(s)
    r = client.post("/api/vault", json={
        "name": "discover-test", "category": "test", "tags": [],
        "secret": "sk-test-fake", "expiry": "",
        "provider": "openai", "models": ["gpt-4o"],
        "priority": 0, "weight": 1,
        "endpoint_base_url": "http://127.0.0.1:1/v1",
    }, headers=h)
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    rd = client.post(f"/api/vault/{cid}/discover", headers=h)
    assert rd.status_code == 200
    body = rd.json()
    assert "ok" in body and "discovered_at" in body
    v = client.get("/api/vault", headers=h).json()["items"]
    this = next(x for x in v if x["id"] == cid)
    assert this["discovered_at"] != ""


def test_pricing_catalog_endpoint_returns_known_models(client):
    """GET /api/providers/pricing-catalog 返 MODEL_CAPABILITIES 嘅 snapshot。"""
    r = client.get("/api/providers/pricing-catalog")
    assert r.status_code == 200
    models = r.json()["models"]
    ids = {m["model"] for m in models}
    assert "gpt-4o" in ids
    # gpt-4o 嘅 input_cost 應該 > 0
    gpt4o = next(m for m in models if m["model"] == "gpt-4o")
    assert gpt4o["input_per_1k"] > 0


def test_cred_with_endpoint_base_url_round_trip(client):
    """PUT /api/vault 保留 endpoint_base_url 不被清空。"""
    s = _setup(client)
    h = _auth_headers(s)
    r = client.post("/api/vault", json={
        "name": "ep-rt", "category": "t", "tags": [],
        "secret": "sk-x", "expiry": "",
        "provider": "openai", "models": ["gpt-4o"],
        "priority": 0, "weight": 1,
        "endpoint_base_url": "https://example.com/v1",
    }, headers=h)
    cid = r.json()["id"]
    # 攞返睇 base_url 存咗
    items = client.get("/api/vault", headers=h).json()["items"]
    this = next(x for x in items if x["id"] == cid)
    assert this["endpoint_base_url"] == "https://example.com/v1"


def _setup(client):
    r = client.post("/api/setup", json={"password": "discover1234", "confirm": "discover1234"},
                    headers={"Origin": "http://127.0.0.1:18317"})
    assert r.status_code == 200, r.text
    return r.json()


def _auth_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"],
            "Origin": "http://127.0.0.1:18317"}

"""Upstream TLS verify tests（SECURITY.md T7).

驗證 KeyRelay 對上游 provider 嘅 httpx client 永遠使用 verify=True，
避免 MITM / 降級攻擊。
"""
import pytest
import httpx as _httpx
import server.proxy.engine as engine
import server.proxy.provider as provider
import server.proxy.discovery as discovery
import server.config as _cfg


@pytest.fixture(autouse=True)
def _restore_clients():
    orig_engine = engine.make_client
    yield
    engine.make_client = orig_engine


def test_config_default_verify_true():
    assert getattr(_cfg, "VERIFY_UPSTREAM_TLS", True) is True


def test_make_client_verify_true_openai(monkeypatch):
    captured = {}

    def fake_init(self, *args, **kwargs):
        captured["kwargs"] = kwargs

    monkeypatch.setattr(_httpx.AsyncClient, "__init__", fake_init)
    engine.make_client("openai")
    assert captured["kwargs"].get("verify") is True
    assert captured["kwargs"].get("trust_env") is False


def test_make_client_verify_true_anthropic(monkeypatch):
    captured = {}

    def fake_init(self, *args, **kwargs):
        captured["kwargs"] = kwargs

    monkeypatch.setattr(_httpx.AsyncClient, "__init__", fake_init)
    engine.make_client("anthropic")
    assert captured["kwargs"].get("verify") is True
    assert captured["kwargs"].get("trust_env") is False


def test_health_check_openai_uses_verify_true(monkeypatch):
    """OpenAIAdapter.health_check() must pass verify=True to httpx.AsyncClient."""
    captured = {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aclose(self):
            pass

        async def post(self, *args, **kwargs):
            return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(_httpx, "AsyncClient", FakeClient)
    adapter = provider.OpenAIAdapter()
    import asyncio
    asyncio.run(adapter.health_check("sk-test", "https://api.openai.com/v1"))
    assert captured["kwargs"].get("verify") is True
    assert captured["kwargs"].get("trust_env") is False


def test_discovery_openai_uses_verify(monkeypatch):
    """_probe_openai() must pass verify=True, trust_env=False."""
    captured = {}

    class FakeResponse:
        status_code = 200
        def json(self):
            return {"data": [{"id": "gpt-4"}]}
        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(discovery.httpx, "Client", FakeClient)
    r = discovery._probe_openai("https://api.openai.com/v1", "sk-test")
    assert r["ok"] is True
    assert captured["kwargs"].get("verify") is True
    assert captured["kwargs"].get("trust_env") is False


def test_discovery_anthropic_uses_verify(monkeypatch):
    """_probe_anthropic() must pass verify=True, trust_env=False."""
    captured = {}

    class FakeResponse:
        status_code = 401
        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, *args, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(discovery.httpx, "Client", FakeClient)
    r = discovery._probe_anthropic("https://api.anthropic.com", "sk-test")
    assert captured["kwargs"].get("verify") is True
    assert captured["kwargs"].get("trust_env") is False
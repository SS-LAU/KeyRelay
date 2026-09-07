"""C1 Metrics tests（P1）。驗證 metrics collector 記錄正確：request/success/failure/tokens/latency/per-key/per-provider。"""
import time
import httpx
from fastapi.testclient import TestClient

from server import db, config, crypto
from server.proxy import engine
import server.proxy.metrics as _metrics


ORIGIN = config.EXPECTED_ORIGIN


def _setup(client: TestClient) -> dict:
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(setup_json: dict) -> dict:
    return {"X-Session-Token": setup_json["session"],
            "X-CSRF-Token": setup_json["csrf"],
            "Origin": ORIGIN}


def _add_key(client: TestClient, setup_json: dict, provider: str = "openai", models=None):
    r = client.post("/api/vault",
                    json={"name": f"{provider}-key", "secret": f"sk-{provider}-123",
                          "provider": provider, "models": models or ["gpt-4o"]},
                    headers=_admin_headers(setup_json))
    assert r.status_code == 200, r.text


def _mock_transport_openai():
    def handler(request):
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "pong"}}],
                "model": "gpt-4o",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            })
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def _mock_transport_anthropic():
    def handler(request):
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "pong"}],
                "model": "claude-3-5-sonnet",
                "usage": {"input_tokens": 8, "output_tokens": 4, "total_tokens": 12},
            })
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_metrics_basic_counts(client, monkeypatch):
    """基本 request/success/failure 計數正確。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    _add_key(client, s, "anthropic", ["claude-3-5-sonnet"])

    # Mock both providers
    def make_mock(provider, *_a, **_kw):
        if provider == "openai":
            return httpx.AsyncClient(transport=_mock_transport_openai(), base_url="http://mock")
        else:
            return httpx.AsyncClient(transport=_mock_transport_anthropic(), base_url="http://mock")
    monkeypatch.setattr(engine, "make_client", make_mock)

    # 2 successful requests
    token = s["proxy_token"]
    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    client.post("/v1/messages",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "claude-3-5-sonnet", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})
    snap = _metrics.metrics.snapshot()
    assert snap["total_requests"] == 2
    assert snap["success_count"] == 2
    assert snap["failure_count"] == 0
    assert snap["success_rate"] == 1.0


def test_metrics_failure_category(client, monkeypatch):
    """失敗會按 category 計數（401→auth_error, 429→rate_limit, transport→transport）。
    
    Note: 每個 error type 會觸發 retry (max_attempts=3)，所以每類會有 3 條 metric records。
    """
    _metrics.metrics.reset()
    s = _setup(client)
    token = s["proxy_token"]

    # Test 1: 401 → DISABLE (auth_error) - use fresh key
    _add_key(client, s, "openai", ["gpt-4o"])
    def handler_401(request):
        return httpx.Response(401, json={"error": "invalid key"})
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_401), base_url="http://mock"))
    try:
        client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    except Exception:
        pass  # 401 會 raise ProxyError

    # Test 2: 429 → COOLDOWN (rate_limit) - use fresh key
    _add_key(client, s, "openai", ["gpt-4o"])
    def handler_429(request):
        return httpx.Response(429, json={"error": "rate limited"}, headers={"retry-after": "1"})
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_429), base_url="http://mock"))
    try:
        client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    except Exception:
        pass

    # Test 3: transport error - use fresh key
    _add_key(client, s, "openai", ["gpt-4o"])
    def handler_err(request):
        raise httpx.ConnectError("connection failed")
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_err), base_url="http://mock"))
    try:
        client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    except Exception:
        pass

    snap = _metrics.metrics.snapshot()
    # 每個 error type: 1 次 attempt 有 response, 後續 retry 因無 eligible key 產生 503
    # 實際上每類約 3 條 records (max_attempts=3)
    assert snap["total_requests"] >= 3  # 至少 3 個請求嘗試
    assert snap["failure_count"] >= 3
    assert snap["failures_by_category"].get("auth_error", 0) >= 1
    assert snap["failures_by_category"].get("rate_limit", 0) >= 1
    assert snap["failures_by_category"].get("transport", 0) >= 1


def test_metrics_tokens_recorded(client, monkeypatch):
    """有 usage 的 response 會累加 prompt/completion/total tokens。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    token = s["proxy_token"]

    def handler_with_usage(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        })
    monkeypatch.setattr(engine, "make_client",
               lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_with_usage), base_url="http://mock"))

    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})

    snap = _metrics.metrics.snapshot()
    assert snap["total_requests"] == 1
    assert snap["success_count"] == 1
    assert snap["tokens"]["prompt"] == 100
    assert snap["tokens"]["completion"] == 50
    assert snap["tokens"]["total"] == 150
    assert snap["tokens"]["requests_with_tokens"] == 1


def test_metrics_latency_histogram(client, monkeypatch):
    """latency histogram buckets 正確累積。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    token = s["proxy_token"]

    def handler_delay(request):
        time.sleep(0.05)  # ~50ms
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })
    monkeypatch.setattr(engine, "make_client",
               lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_delay), base_url="http://mock"))

    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})

    snap = _metrics.metrics.snapshot()
    assert snap["total_requests"] == 1
    hist = snap["latency_ms"]["histogram"]
    assert sum(hist.values()) == 1
    assert snap["latency_ms"]["avg"] >= 40  # ~50ms
    assert snap["latency_ms"]["p50"] >= 40
    assert snap["latency_ms"]["p95"] >= 40


def test_metrics_per_key_and_per_provider(client, monkeypatch):
    """per-key / per-provider breakdown 正確。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    _add_key(client, s, "anthropic", ["claude-3-5-sonnet"])
    token = s["proxy_token"]

    def handler_ok(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })
    monkeypatch.setattr(engine, "make_client",
               lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_ok), base_url="http://mock"))

    # 2 requests via openai, 1 via anthropic
    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    client.post("/v1/messages",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "claude-3-5-sonnet", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]})

    snap = _metrics.metrics.snapshot()
    assert snap["total_requests"] == 3
    # per-provider
    assert "openai" in snap["by_provider"]
    assert "anthropic" in snap["by_provider"]
    assert snap["by_provider"]["openai"]["requests"] == 2
    assert snap["by_provider"]["anthropic"]["requests"] == 1
    assert snap["by_provider"]["openai"]["success"] == 2
    assert snap["by_provider"]["anthropic"]["success"] == 1
    # per-key
    assert len(snap["by_key"]) >= 2


def test_metrics_reset():
    """reset() 清空所有計數。"""
    _metrics.metrics.record(key_id=1, key_name="k1", provider="openai", status=200, duration_ms=100, tokens={"total_tokens": 10})
    assert _metrics.metrics.snapshot()["total_requests"] == 1
    _metrics.metrics.reset()
    assert _metrics.metrics.snapshot()["total_requests"] == 0
    assert _metrics.metrics.snapshot()["by_key"] == {}


def test_metrics_api_endpoint(client):
    """/api/metrics endpoint 返回完整 snapshot（需 session）。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    token = s["proxy_token"]

    def handler_ok(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(engine, "make_client",
               lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_ok), base_url="http://mock"))

    # Make a request to generate metrics
    client.post("/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})

    # Now call /api/metrics with admin session
    resp = client.get("/api/metrics",
                      headers=_admin_headers(s))
    mp.undo()
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "total_requests" in data
    assert "success_count" in data
    assert "failure_count" in data
    assert "tokens" in data
    assert "latency_ms" in data
    assert "by_key" in data
    assert "by_provider" in data


# Spec test name alias
test_request_count = test_metrics_basic_counts


# ========== C3 Dashboard UI integration tests ==========
def test_dashboard_static_files_served(client):
    """C3-1: 靜態 assets（index.html / styles.css）被正确 serve。
    （app.js 已刪除：死碼——index.html 冇 load 佢，真邏輯喺 inline script，見 CLAUDE.md）"""
    for path in ["/", "/index.html", "/styles.css"]:
        r = client.get(path)
        assert r.status_code == 200, f"Missing static asset: {path} ({r.status_code})"
    # index.html 應有真·dashboard 標記（唔係舊原型）
    html = client.get("/index.html").text
    assert 'data-view="dashboard"' in html, "dashboard view 標記缺失"
    assert "renderTrendChart" in html, "trends 線圖功能缺失"


def test_dashboard_health_endpoint(client):
    """C3-2: GET /api/health 回 proxy_ready / count / keys 三個必要欄位。"""
    s = _setup(client)
    r = client.get("/api/health", headers=_admin_headers(s))
    assert r.status_code == 200, r.text
    data = r.json()
    assert "proxy_ready" in data, "health missing proxy_ready"
    assert "count" in data, "health missing count"
    assert "keys" in data, "health missing keys"
    assert isinstance(data["proxy_ready"], bool)
    assert isinstance(data["keys"], list)


def test_dashboard_metrics_endpoint_complete_schema(client):
    """C3-3: GET /api/metrics 回完整 schema（同 C1），frontend 可以安全 consume。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    token = s["proxy_token"]
    r = client.get("/api/metrics", headers=_admin_headers(s))
    assert r.status_code == 200, r.text
    data = r.json()
    required = [
        "total_requests", "success_count", "failure_count", "success_rate",
        "failures_by_category", "tokens", "latency_ms", "by_key", "by_provider",
    ]
    for k in required:
        assert k in data, f"metrics missing required key: {k}"


def test_dashboard_frontend_calls_api_endpoints():
    """C3-4: index.html（真·dashboard）有引用 /api/health、/api/metrics、/api/agents。"""
    import pathlib
    ROOT = pathlib.Path(__file__).resolve().parent.parent
    js = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert "/api/health" in js, "dashboard.html 冇打 /api/health，dashboard 無法顯示 proxy 狀態"
    assert "/api/metrics" in js, "dashboard.html 冇打 /api/metrics，dashboard 無法顯示用量"
    # Phase 1 代理管理模塊應已接 /api/agents
    assert "/api/agents" in js, "dashboard.html 冇打 /api/agents，代理管理模塊未接 API"


def test_dashboard_health_after_successful_request(client):
    """C3-5: 打過一次 proxy 成功 request 後，/api/health 顯示正確 stats。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    token = s["proxy_token"]

    def handler_ok(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "pong"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })
    import pytest as _pytest
    mp = _pytest.MonkeyPatch()
    mp.setattr(engine, "make_client",
               lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_ok), base_url="http://mock"))
    try:
        client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        mp.undo()

    # After a successful request, health should show count=1 (and key healthy)
    r = client.get("/api/health", headers=_admin_headers(s))
    assert r.status_code == 200
    health = r.json()
    assert health["count"] == 1, f"Expected 1 key, got {health['count']}"
    assert health["proxy_ready"] is True


def test_dashboard_metrics_after_request(client):
    """C3-6: 打過 request 後，/api/metrics 正確記錄 success_count / tokens / latency。"""
    _metrics.metrics.reset()
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    token = s["proxy_token"]

    def handler_ok(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "pong"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 2, "completion_tokens": 3},
        })
    import pytest as _pytest
    mp = _pytest.MonkeyPatch()
    mp.setattr(engine, "make_client",
               lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler_ok), base_url="http://mock"))
    try:
        client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        mp.undo()

    r = client.get("/api/metrics", headers=_admin_headers(s))
    data = r.json()
    assert data["total_requests"] >= 1, "At least 1 request should be recorded"
    assert data["success_count"] >= 1, "Success count should be >= 1"
    assert data["tokens"]["prompt"] >= 2, "Prompt tokens should be >= 2"
    assert data["tokens"]["completion"] >= 3, "Completion tokens should be >= 3"
    assert data["by_provider"].get("openai", {}).get("requests", 0) >= 1
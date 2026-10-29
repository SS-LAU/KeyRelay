"""Phase 2B-1 / 2C-1 / 2C-2 驗證：

- 2B-1 跨 provider fallback：OpenAI 失敗 → Anthropic 接手，回應轉碼成 client 格式
- 2C-1 cost tracking：成功 request 記錄 cost_usd（by_key / by_provider / total）
- 2C-2 budget：超額即 auto-disable key + log
"""
import sys, os, json
import pytest
import httpx
from fastapi.testclient import TestClient

KEYRELAY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if KEYRELAY not in sys.path:
    sys.path.insert(0, KEYRELAY)

import server.config as config

# ⚠️ 呢個檔**唔可以**喺 import 階段改 `config.DB_PATH` 去自己個 /tmp DB。
# config 係全 suite 共享嘅模組，import 階段改佢會永久污染其他所有 test，
# 令 conftest 嘅「絕對唔准寫入真實 vault.db」安全閘對成個 suite 失效
# （2026-10-29 實測：全 suite 442 errors，全部係安全閘開火）。
# 隔離唔使自己搞：conftest 嘅 autouse `clean_state()` 每個 test 前後都會
# DELETE 晒 credentials/users/vault_meta/events → 每個 test 本身已經係乾淨 DB。

import server.db as db
import server.proxy.engine as engine
import server.proxy.budget as _budget
import server.proxy.metrics as _metrics


@pytest.fixture(autouse=True)
def _restore_make_client():
    """呢個檔好多 test 直接 `engine.make_client = lambda...` 做樁，
    冇還原會洩漏去之後嘅 test（實戰：test_upstream_tls_verify 捉到 leaked stub
    冇 forwarding verify/trust_env → TLS 測試假失敗）。autouse 保證每個 test 後還原。"""
    orig = engine.make_client
    yield
    engine.make_client = orig


def _transport(openai_status=200, anthropic_status=200, anthropic_text="anthropic-pong"):
    def handler(request):
        if request.url.path.endswith("/chat/completions"):
            if openai_status != 200:
                return httpx.Response(openai_status, json={"error": "rate limited"},
                                     headers={"Retry-After": "1"})
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "openai-pong"}}],
                "model": "gpt-4o",
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })
        if request.url.path.endswith("/messages"):
            if anthropic_status != 200:
                return httpx.Response(anthropic_status, json={"error": "overload"})
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": anthropic_text}],
                "model": "claude-sonnet-4-0",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "stop_reason": "end_turn",
            })
        return httpx.Response(404)
    return httpx.MockTransport(handler)


@pytest.fixture
def cli():
    transport = _transport()
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=transport, base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        yield c
        _clean()


def _clean():
    engine.lock()
    import server.main as _m
    _m.UNLOCKED["dek"] = None
    db.set_proxy_token_hash(None)
    with db._conn() as conn:
        conn.execute("DELETE FROM credentials")
        conn.execute("DELETE FROM users")
        conn.execute("DELETE FROM vault_meta")
    _metrics.metrics.reset()
    _budget.tracker._budgets.clear()


def _setup_and_keys(c, openai_models, anthropic_models):
    r = c.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
               headers={"Origin": "http://127.0.0.1:18317"})
    s = r.json()
    hdr = {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"],
           "Origin": "http://127.0.0.1:18317"}
    c.post("/api/vault", json={"name": "openai-k", "secret": "sk-openai", "provider": "openai",
                               "models": openai_models}, headers=hdr)
    c.post("/api/vault", json={"name": "anthropic-k", "secret": "sk-anthropic", "provider": "anthropic",
                               "models": anthropic_models}, headers=hdr)
    return s


def test_cross_provider_fallback_non_stream():
    """OpenAI gpt-4o 失敗(429) → 跨去 Anthropic claude-sonnet-4-0，回應轉碼成 OpenAI 格式。"""
    transport = _transport(openai_status=429)
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=transport, base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_and_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        r = c.post("/v1/chat/completions",
                   json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                   headers={"Authorization": f"Bearer {s['proxy_token']}"})
        assert r.status_code == 200, r.text
        body = r.json()
        # client 係 OpenAI 格式（因為 hit /v1/chat/completions）
        assert body["object"] == "chat.completion"
        assert body["choices"][0]["message"]["content"] == "anthropic-pong"
        # cost 應記錄（Anthropic claude-sonnet-4-0 有 pricing）
        snap = _metrics.metrics.snapshot()
        assert snap["cost_usd"] > 0, snap
        assert snap["by_provider"]["anthropic"]["requests"] == 1
        assert snap["by_provider"]["openai"]["requests"] == 1  # 第一次試過 openai（429）


def test_cross_provider_fallback_stream():
    """跨 provider streaming：buffer + 轉碼成 OpenAI SSE，唔會漏 Anthropic 格式。"""
    transport = _transport(openai_status=429)
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=transport, base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_and_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        with c.stream("POST", "/v1/chat/completions",
                      json={"model": "gpt-4o", "stream": True,
                            "messages": [{"role": "user", "content": "hi"}]},
                      headers={"Authorization": f"Bearer {s['proxy_token']}"}) as r:
            assert r.status_code == 200, r.read()
            text = "".join(chunk for chunk in r.iter_text())
        # 應該係 OpenAI SSE（data: {...} / data: [DONE]），唔係 Anthropic event 格式
        assert "data: [DONE]" in text
        assert "anthropic-pong" in text
        assert "event: message_start" not in text  # 冇漏 Anthropic 原生 SSE


def test_cost_tracking_same_provider():
    """同 provider 成功都記 cost。"""
    transport = _transport()
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=transport, base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_and_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        r = c.post("/v1/chat/completions",
                   json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                   headers={"Authorization": f"Bearer {s['proxy_token']}"})
        assert r.status_code == 200
        snap = _metrics.metrics.snapshot()
        # gpt-4o: in=0.005/1K, out=0.015/1K → (10*0.005 + 5*0.015)/1000
        expected = (10 * 0.005 + 5 * 0.015) / 1000.0
        assert abs(snap["cost_usd"] - expected) < 1e-9, (snap["cost_usd"], expected)
        assert snap["by_provider"]["openai"]["cost_usd"] == snap["cost_usd"]


def test_budget_auto_disable():
    """set 低 budget，成功 request 後超額 → key 被 disable。"""
    transport = _transport(openai_status=429)  # openai 失敗，走 anthropic
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=transport, base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_and_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        hdr = {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"],
               "Origin": "http://127.0.0.1:18317"}
        # 搵 anthropic key id
        keys = engine.POOL.get_all_keys()
        ak = [k for k in keys if k.provider == "anthropic"][0]
        # set 極低 budget（0.0000001 USD）令第一次成功就超額
        c.post("/api/budget", json={"key_id": ak.id, "limit_usd": 0.0000001}, headers=hdr)
        r = c.post("/v1/chat/completions",
                   json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                   headers={"Authorization": f"Bearer {s['proxy_token']}"})
        assert r.status_code == 200
        # anthropic key 應被 disable（budget_exceeded）
        ak2 = [k for k in engine.POOL.get_all_keys() if k.provider == "anthropic"][0]
        assert ak2.health_state().value == "disabled", ak2.health_state()
        bs = _budget.tracker.state()
        assert any(b["key_id"] == ak.id and b["exceeded"] for b in bs)


def test_streaming_cost_tracking():
    """同 provider streaming：從 SSE 抽 usage 記 cost（2C-1 補 streaming 缺口）。"""
    def sse_handler(request):
        if request.url.path.endswith("/chat/completions"):
            body = (
                "data: {\"choices\":[{\"delta\":{\"content\":\"Hel\"}}]}\n\n"
                "data: {\"choices\":[{\"delta\":{\"content\":\"lo\"}}]}\n\n"
                "data: {\"choices\":[{\"delta\":{}}],\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":7,\"total_tokens\":19}}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=body.encode(),
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(404)
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(sse_handler), base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_and_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        with c.stream("POST", "/v1/chat/completions",
                      json={"model": "gpt-4o", "stream": True,
                            "messages": [{"role": "user", "content": "hi"}]},
                      headers={"Authorization": f"Bearer {s['proxy_token']}"}) as r:
            assert r.status_code == 200, r.read()
            text = "".join(chunk for chunk in r.iter_text())
        # SSE 完整收尾，content chunk 都有（Hel / lo 分兩個 delta）
        assert "data: [DONE]" in text
        assert '"content":"Hel"' in text
        assert '"content":"lo"' in text
        # cost 應記錄（gpt-4o: in=0.005/1K, out=0.015/1K）
        snap = _metrics.metrics.snapshot()
        expected = (12 * 0.005 + 7 * 0.015) / 1000.0
        assert abs(snap["cost_usd"] - expected) < 1e-9, (snap["cost_usd"], expected)
        assert snap["by_provider"]["openai"]["cost_usd"] == snap["cost_usd"]
        assert snap["tokens"]["total"] == 19, snap["tokens"]


def test_streaming_budget_auto_disable():
    """streaming 成功都要扣 budget，超額 → key disable。"""
    def sse_handler(request):
        if request.url.path.endswith("/chat/completions"):
            body = (
                "data: {\"choices\":[{\"delta\":{}}],\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":7,\"total_tokens\":19}}\n\n"
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, content=body.encode(),
                                  headers={"Content-Type": "text/event-stream"})
        return httpx.Response(404)
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(sse_handler), base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_and_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        hdr = {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"],
               "Origin": "http://127.0.0.1:18317"}
        keys = engine.POOL.get_all_keys()
        ok = [k for k in keys if k.provider == "openai"][0]
        c.post("/api/budget", json={"key_id": ok.id, "limit_usd": 0.0000001}, headers=hdr)
        with c.stream("POST", "/v1/chat/completions",
                      json={"model": "gpt-4o", "stream": True,
                            "messages": [{"role": "user", "content": "hi"}]},
                      headers={"Authorization": f"Bearer {s['proxy_token']}"}) as r:
            assert r.status_code == 200
            "".join(r.iter_text())
        ok2 = [k for k in engine.POOL.get_all_keys() if k.provider == "openai"][0]
        assert ok2.health_state().value == "disabled", ok2.health_state()

"""Provider contract（micro-contract #4 / A3）— 所有 adapter 過同一 contract。

驗證：parse_incoming / serialize_request / parse_response / format_response /
normalize_error / default_models / health_check 喺每個 adapter 都一致可用，
且 round-trip 唔會失落核心欄位（禁 if-elif 分支）。
"""
import asyncio

import httpx

from server.proxy import provider as P


def _incoming_openai():
    return {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "max_tokens": 100,
        "temperature": 0.5,
        "extra_field": "keep",
    }


def _incoming_anthropic():
    return {
        "model": "claude-sonnet-4-0",
        "system": "be nice",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 200,
        "stream": False,
        "temperature": 0.7,
    }


def _incoming_google():
    return {
        "model": "gemini-1.5-pro",
        "system": "be helpful",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 150,
        "stream": False,
        "temperature": 0.3,
    }


def _incoming_custom():
    return {
        "model": "custom-model-v1",
        "messages": [{"role": "user", "content": "test"}],
        "max_tokens": 500,
        "temperature": 0.8,
    }


def test_all_adapters_present():
    assert set(P.ADAPTERS) == {"openai", "anthropic", "google", "custom"}
    for a in P.ADAPTERS.values():
        assert isinstance(a, P.ProviderAdapter)


def test_openai_parse_and_format_roundtrip():
    a = P.ADAPTERS["openai"]
    nr = a.parse_incoming(_incoming_openai())
    assert nr.model == "gpt-4o"
    assert nr.messages[0]["content"] == "hi"
    assert nr.max_tokens == 100
    assert nr.extra.get("extra_field") == "keep"

    path, headers, body = a.serialize_request(nr, "sk-test")
    assert path == "/chat/completions"
    assert headers["Authorization"] == "Bearer sk-test"
    assert body["model"] == "gpt-4o"
    assert body["extra_field"] == "keep"

    raw = {"choices": [{"message": {"content": "world"}}], "model": "gpt-4o",
           "usage": {"prompt_tokens": 1, "completion_tokens": 2}}
    nr_out = a.parse_response(raw)
    assert nr_out.text == "world"
    out = a.format_response(nr_out)
    assert out["choices"][0]["message"]["content"] == "world"
    assert out["usage"]["prompt_tokens"] == 1


def test_anthropic_parse_and_format_roundtrip():
    a = P.ADAPTERS["anthropic"]
    nr = a.parse_incoming(_incoming_anthropic())
    assert nr.model == "claude-sonnet-4-0"
    # system 應被抽到 messages 開頭
    assert nr.messages[0] == {"role": "system", "content": "be nice"}
    assert nr.max_tokens == 200

    path, headers, body = a.serialize_request(nr, "sk-ant-test")
    assert path == "/v1/messages"
    assert headers["x-api-key"] == "sk-ant-test"
    assert body["system"] == "be nice"
    assert body["messages"][0]["role"] == "user"

    raw = {"content": [{"type": "text", "text": "bonjour"}], "model": "claude-sonnet-4-0",
           "usage": {"input_tokens": 1, "output_tokens": 2}}
    nr_out = a.parse_response(raw)
    assert nr_out.text == "bonjour"
    out = a.format_response(nr_out)
    assert out["content"][0]["text"] == "bonjour"
    assert out["stop_reason"] == "end_turn"


def test_google_parse_and_format_roundtrip():
    a = P.ADAPTERS["google"]
    nr = a.parse_incoming(_incoming_google())
    assert nr.model == "gemini-1.5-pro"
    # system 應被抽到 messages 開頭
    assert nr.messages[0] == {"role": "system", "content": "be helpful"}
    assert nr.max_tokens == 150
    assert nr.temperature == 0.3

    path, headers, body = a.serialize_request(nr, "google-key-123")
    assert path == "/v1beta/models/generateContent"
    assert headers["x-goog-api-key"] == "google-key-123"
    assert "contents" in body
    assert "generationConfig" in body
    assert body["generationConfig"]["maxOutputTokens"] == 150
    assert body["generationConfig"]["temperature"] == 0.3
    # systemInstruction should be present
    assert "systemInstruction" in body

    raw = {"candidates": [{"content": {"parts": [{"text": "你好"}]}, "finishReason": "STOP"}],
           "modelVersion": "gemini-1.5-pro",
           "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "totalTokenCount": 8}}
    nr_out = a.parse_response(raw)
    assert nr_out.text == "你好"
    assert nr_out.usage["prompt_tokens"] == 5
    assert nr_out.usage["completion_tokens"] == 3
    out = a.format_response(nr_out)
    assert out["choices"][0]["message"]["content"] == "你好"
    assert out["usage"]["prompt_tokens"] == 5


def test_custom_parse_and_format_roundtrip():
    a = P.ADAPTERS["custom"]
    nr = a.parse_incoming(_incoming_custom())
    assert nr.model == "custom-model-v1"
    assert nr.max_tokens == 500
    assert nr.temperature == 0.8

    path, headers, body = a.serialize_request(nr, "custom-key-456")
    assert path == "/chat/completions"
    assert headers["Authorization"] == "Bearer custom-key-456"
    assert body["model"] == "custom-model-v1"

    raw = {"choices": [{"message": {"content": "custom response"}}],
           "model": "custom-model-v1",
           "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    nr_out = a.parse_response(raw)
    assert nr_out.text == "custom response"
    out = a.format_response(nr_out)
    assert out["choices"][0]["message"]["content"] == "custom response"
    assert out["usage"]["completion_tokens"] == 5


def test_normalize_error_consistent_across_adapters():
    # 所有 adapter 對同一 status 必須回同一 NormalizedError.category（canonical = 04-proxy §3）
    for a in P.ADAPTERS.values():
        assert a.normalize_error(401, {}).category == "auth_error"
        assert a.normalize_error(403, {}).category == "auth_error"
        assert a.normalize_error(429, {}).category == "rate_limit"
        assert a.normalize_error(400, {}).category == "client_error"
        assert a.normalize_error(500, {}).category == "server_error"
        assert a.normalize_error(503, {}).category == "server_error"
        # 2xx → success（F37 防 B2 重試成功請求）
        assert a.normalize_error(200, {}).category == "success"
        # Retry-After header 應被抽成 retry_after（provider 自負，唔關 classifier 事）
        ne = a.normalize_error(429, {}, headers={"Retry-After": "30"})
        assert ne.retry_after == 30.0


def test_classify_status_canonical():
    assert P.classify_status(401) == P.FailureClass.DISABLE
    assert P.classify_status(429) == P.FailureClass.COOLDOWN
    assert P.classify_status(400) == P.FailureClass.NO_FAILOVER
    assert P.classify_status(408) == P.FailureClass.RETRY
    assert P.classify_status(502) == P.FailureClass.RETRY


def test_health_check_runs_and_returns_dict():
    a = P.ADAPTERS["openai"]
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"ok": True})
    )
    async def run():
        async with httpx.AsyncClient(transport=transport) as c:
            return await a.health_check("sk-x", "http://mock", client=c)
    res = asyncio.run(run())
    assert isinstance(res, dict)
    assert res["status"] in ("healthy", "degraded", "unknown")

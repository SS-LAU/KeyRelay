"""Streaming cost tracking（B）。

發現：streaming 收費管線（engine 收尾抽 usage → 計 cost → 扣 budget）其實已接通，
但 upstream 冇被要求回 usage。OpenAI / Custom（SiliconFlow）streaming 一定要 request
落 `stream_options:{include_usage:true}`，最尾 chunk 先會帶 `usage`；否則 `_usage_from_sse`
搵唔到 → cost 靜默 0。

呢個 file 驗兩件事：
  1. adapter 喺 streaming 時向上游注入 include_usage=true（unit）
  2. 整條 streaming 路徑真係計到 cost（integration，用 SSE mock upstream）
"""
import json

import httpx
import pytest

from server import config
from server.proxy import engine, metrics as _metrics
from server.proxy.provider import OpenAIAdapter, CustomAdapter, NormalizedRequest


ORIGIN = config.EXPECTED_ORIGIN

# 模擬 upstream SSE：最尾一個 chunk 帶 usage（依賴 include_usage=true 先有）
SSE_BODY = (
    'data: {"id":"x","object":"chat.completion.chunk",'
    '"choices":[{"delta":{"role":"assistant"}}]}\n\n'
    'data: {"id":"x","object":"chat.completion.chunk",'
    '"choices":[{"delta":{"content":"Hi"}}]}\n\n'
    'data: {"id":"x","object":"chat.completion.chunk",'
    '"choices":[{"delta":{}}],'
    '"usage":{"prompt_tokens":7,"completion_tokens":4,"total_tokens":11}}\n\n'
    'data: [DONE]\n\n'
)


# ---------------- unit：adapter 注入邏輯 ----------------
def test_openai_injects_stream_usage_when_streaming():
    _, _, body = OpenAIAdapter().serialize_request(
        NormalizedRequest(model="gpt-4o", messages=[{"role": "user", "content": "hi"}], stream=True),
        "sk-x",
    )
    assert body["stream"] is True
    assert body["stream_options"]["include_usage"] is True


def test_openai_forces_usage_even_if_client_false():
    _, _, body = OpenAIAdapter().serialize_request(
        NormalizedRequest(model="gpt-4o", messages=[{}], stream=True,
                          extra={"stream_options": {"include_usage": False}}),
        "sk-x",
    )
    # client 㩒咗 false → 我哋要強行 true，否則計唔到 cost
    assert body["stream_options"]["include_usage"] is True


def test_openai_no_stream_options_when_not_streaming():
    _, _, body = OpenAIAdapter().serialize_request(
        NormalizedRequest(model="gpt-4o", messages=[{}], stream=False), "sk-x",
    )
    assert "stream_options" not in body


def test_custom_injects_stream_usage_when_streaming():
    # SiliconFlow 係 custom provider，路徑同上
    _, _, body = CustomAdapter().serialize_request(
        NormalizedRequest(model="gpt-4o", messages=[{"role": "user", "content": "hi"}], stream=True),
        "sk-x",
    )
    assert body["stream_options"]["include_usage"] is True


def test_custom_forces_usage_even_if_client_false():
    _, _, body = CustomAdapter().serialize_request(
        NormalizedRequest(model="gpt-4o", messages=[{}], stream=True,
                          extra={"stream_options": {"include_usage": False}}),
        "sk-x",
    )
    assert body["stream_options"]["include_usage"] is True


def test_custom_no_stream_options_when_not_streaming():
    _, _, body = CustomAdapter().serialize_request(
        NormalizedRequest(model="gpt-4o", messages=[{}], stream=False), "sk-x",
    )
    assert "stream_options" not in body


def test_usage_from_sse_takes_last_not_sum_across_chunks():
    """SiliconFlow 等 provider 每個 chunk 都帶 cumulative usage，
    `_usage_from_sse` 必須取最後見到嘅值，唔可以累加（否則 tokens 爆幾倍）。"""
    from server.proxy.engine import _usage_from_sse
    sse = (
        'data: {"choices":[{"delta":{"content":"a"}}],'
        '"usage":{"prompt_tokens":10,"completion_tokens":1,"total_tokens":11}}\n\n'
        'data: {"choices":[{"delta":{"content":"b"}}],'
        '"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}\n\n'
        'data: {"choices":[{"delta":{}}],'
        '"usage":{"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}}\n\n'
        'data: [DONE]\n\n'
    )
    u = _usage_from_sse(sse, "openai")
    # 取最後 chunk：prompt 10 + completion 3 = 13（唔係 30+6=36）
    assert u == {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}


# ---------------- integration：整條 streaming 路徑計到 cost ----------------
def _setup(c):
    r = c.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
               headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], "Origin": ORIGIN}


def _sse_transport(captured):
    def handler(request):
        try:
            captured.append(json.loads(request.content))
        except Exception:
            pass
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, text=SSE_BODY,
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def test_streaming_charges_cost_and_requests_usage(client, monkeypatch):
    captured = []
    transport = _sse_transport(captured)
    monkeypatch.setattr(
        engine, "make_client",
        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=transport, base_url="http://mock"),
    )

    s = _setup(client)
    r = client.post("/api/vault",
                    json={"name": "oa-key", "secret": "sk-oa-123", "provider": "openai",
                          "models": ["gpt-4o"]},
                    headers=_admin_headers(s))
    assert r.status_code == 200, r.text

    resp = client.post("/v1/chat/completions",
                       json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                             "stream": True},
                       headers={"Authorization": f"Bearer {s['proxy_token']}"})
    assert resp.status_code == 200, resp.text
    assert "data: [DONE]" in resp.text
    assert "Hi" in resp.text

    # upstream 必須收到 include_usage=true
    assert captured, "upstream 冇收到 request body"
    assert captured[0].get("stream_options", {}).get("include_usage") is True

    # cost 必須 > 0（7*0.005 + 4*0.015 = 0.095）
    snap = _metrics.metrics.snapshot()
    assert snap["cost_usd"] > 0, snap
    assert snap["tokens"]["total"] == 11
    assert snap["by_provider"]["openai"]["cost_usd"] > 0


def test_streaming_cost_with_client_false_stream_options(client, monkeypatch):
    """client 自己㩒咗 include_usage=false，我哋要強行 true → 照樣計到 cost。"""
    captured = []
    transport = _sse_transport(captured)
    monkeypatch.setattr(
        engine, "make_client",
        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=transport, base_url="http://mock"),
    )

    s = _setup(client)
    r = client.post("/api/vault",
                    json={"name": "oa-key", "secret": "sk-oa-123", "provider": "openai",
                          "models": ["gpt-4o"]},
                    headers=_admin_headers(s))
    assert r.status_code == 200, r.text

    resp = client.post("/v1/chat/completions",
                       json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                             "stream": True, "stream_options": {"include_usage": False}},
                       headers={"Authorization": f"Bearer {s['proxy_token']}"})
    assert resp.status_code == 200, resp.text
    assert captured[0]["stream_options"]["include_usage"] is True

    snap = _metrics.metrics.snapshot()
    assert snap["cost_usd"] > 0, snap

"""Milestone B5 — Observability / 結構化活動日誌 測試。

守開發守則 #4：log 只記 metadata，絕不記 secret / prompt / response / completion。
formatter 層（activitylog._sanitize）強制屏蔽，即使 caller 誤傳都唔會落 log。

核心斷言：
- test_no_secret_in_log    ：真 request 走 engine.handle，secret 唔出現喺任何 record
- test_no_prompt_in_log    ：request body 含 prompt，prompt 唔出現喺任何 record
- test_forbidden_keys_*    ：formatter 層直接 redact
- test_metadata_recorded_* ：metadata（key_id/provider/action/category）有正確落檔
- test_failure_logs_category_not_body ：429 失敗只記 category，唔記 upstream body
"""
import asyncio

import httpx
import pytest

from server import config, db
from server.proxy import engine, activitylog
from server.proxy.keypool import KeyPool


# 測試唔使退避，加速
@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_BASE", 0)


@pytest.fixture
def capture():
    recs = activitylog.activity.enable_capture()
    yield recs
    activitylog.activity.disable_capture()


# ---------------- helpers（同 test_retry 風格）----------------
def _load_pool(keys: list[dict]):
    p = KeyPool()
    p.load(keys)
    engine.POOL = p
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    db.set_proxy_token_hash("x")


def _status_transport(status_map: dict, retry_after_map: dict | None = None):
    calls = []
    def handler(request):
        calls.append(1)
        h = request.headers
        secret = ""
        if "authorization" in h:
            secret = h["authorization"].split(" ", 1)[1]
        elif "x-api-key" in h:
            secret = h["x-api-key"]
        status = status_map.get(secret, 200)
        hdrs = {}
        if retry_after_map and secret in retry_after_map:
            hdrs["Retry-After"] = str(retry_after_map[secret])
        if 200 <= status < 300:
            if request.url.path.endswith("/chat/completions"):
                return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                                 "model": "gpt-4o",
                                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1}}, headers=hdrs)
            if request.url.path.endswith("/messages"):
                return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}],
                                                 "model": "claude-x",
                                                 "usage": {"input_tokens": 1, "output_tokens": 1}}, headers=hdrs)
        return httpx.Response(status, json={"error": "boom"}, headers=hdrs)
    return handler, calls


def _install(transport, monkeypatch):
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(transport), base_url="http://mock"))


# httpx 0.28 MockTransport + client.stream() 對 bytes content 會 StreamConsumed（已知行為），
# 而 handle_stream 全 codebase 冇 streaming 測試。B5 只驗 log，用隔離嘅 fake async client 測
# handle_stream 嘅 log 路徑（唔碰真 httpx streaming，唔擴 scope）。
class _FakeStreamResp:
    status_code = 200

    def __init__(self, chunks):
        self._chunks = chunks

    async def aiter_raw(self):
        for c in self._chunks:
            yield c

    async def aread(self):
        return b"".join(self._chunks)


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aenter__(self):
        self._resp = _FakeStreamResp(self._chunks)
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeStreamClient:
    def __init__(self, chunks):
        self._chunks = chunks

    def stream(self, method, url, headers=None, json=None, **kwargs):
        return _FakeStream(self._chunks)

    async def aclose(self):
        pass


def _flatten(records):
    """所有 record 嘅 key + value 攞出嚟做一個大 string，方便斷言 secret/prompt 唔出現。"""
    parts = []
    for rec in records:
        for k, v in rec.items():
            parts.append(str(k))
            parts.append(str(v))
    return " ".join(parts)


# ---------------- spec 指定：test_no_secret_in_log ----------------
def test_no_secret_in_log(monkeypatch, capture):
    SECRET = "sk-ant-api03-fake33333333333333333333333333333333"
    _load_pool([{"id": 1, "name": "k1", "provider": "openai", "secret": SECRET}])
    handler, calls = _status_transport({SECRET: 200})
    _install(handler, monkeypatch)
    r = asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert r["choices"][0]["message"]["content"] == "ok"
    flat = _flatten(activitylog.activity.records())
    assert SECRET not in flat, "secret 唔可以出現喺 log"


# ---------------- spec 指定：test_no_prompt_in_log ----------------
def test_no_prompt_in_log(monkeypatch, capture):
    PROMPT = "MY_SECRET_PROMPT_WORD_9F3A2B"
    _load_pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    handler, calls = _status_transport({"s1": 200})
    _install(handler, monkeypatch)
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": PROMPT}]}
    r = asyncio.run(engine.handle("openai", body))
    assert r["choices"][0]["message"]["content"] == "ok"
    flat = _flatten(activitylog.activity.records())
    assert PROMPT not in flat, "request prompt 唔可以出現喺 log"


# ---------------- formatter 層：forbidden key 直接 redact ----------------
def test_forbidden_keys_redacted(capture):
    rec = activitylog.activity.record("test_event",
        secret="sk-ant-api03-fake33333333333333333333333333333333",
        prompt="tell me the secret",
        messages=[{"role": "user", "content": "x"}],
        response="the answer is 42",
        key_id=1, provider="openai")
    assert rec["secret"] == "<redacted:forbidden-key>"
    assert rec["prompt"] == "<redacted:forbidden-key>"
    assert rec["messages"] == "<redacted:forbidden-key>"
    assert rec["response"] == "<redacted:forbidden-key>"
    # metadata 唔受影響
    assert rec["key_id"] == 1
    assert rec["provider"] == "openai"
    assert rec["event"] == "test_event"


# ---------------- formatter 層：value 掃描 secret pattern ----------------
def test_secret_pattern_scan_redacted(capture):
    rec = activitylog.activity.record("test_event",
        error="upstream replied sk-ant-api03-fake33333333333333333333333333333333 in body")
    assert rec["error"] == "<redacted:secret-pattern>"


# ---------------- 正向外：metadata 有正確落檔（成功路徑）----------------
def test_metadata_recorded_on_success(monkeypatch, capture):
    _load_pool([{"id": 7, "name": "k7", "provider": "openai", "secret": "s7"}])
    handler, calls = _status_transport({"s7": 200})
    _install(handler, monkeypatch)
    r = asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    assert r["choices"][0]["message"]["content"] == "ok"
    recs = activitylog.activity.records()
    events = [x["event"] for x in recs]
    assert "key_selected" in events
    assert "request_success" in events
    sel = next(x for x in recs if x["event"] == "key_selected")
    assert sel["key_id"] == 7
    assert sel["provider"] == "openai"
    assert sel["policy"] == "round_robin"
    assert "secret" not in sel
    succ = next(x for x in recs if x["event"] == "request_success")
    assert succ["status"] == 200


# ---------------- 失敗路徑：只記 category，唔記 upstream body ----------------
def test_failure_logs_category_not_body(monkeypatch, capture):
    _load_pool([{"id": 1, "name": "k1", "provider": "openai", "secret": "s1"}])
    handler, calls = _status_transport({"s1": 429}, retry_after_map={"s1": "30"})
    _install(handler, monkeypatch)
    with pytest.raises(engine.ProxyError):
        asyncio.run(engine.handle("openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}))
    recs = activitylog.activity.records()
    fail = next(x for x in recs if x["event"] == "request_failure")
    assert fail["action"] == "cooldown"
    assert fail["category"] == "rate_limit"
    # upstream response body "boom" 唔可以落 log
    flat = _flatten(recs)
    assert "boom" not in flat


# ---------------- streaming 路徑都有 log，且唔漏 secret ----------------
def test_stream_success_logs_metadata(monkeypatch, capture):
    SECRET = "sk-ant-api03-fake33333333333333333333333333333333"
    _load_pool([{"id": 3, "name": "k3", "provider": "openai", "secret": SECRET}])
    chunks = [b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n', b'data: [DONE]\n\n']
    monkeypatch.setattr(engine, "make_client", lambda provider, *_a, **_kw: _FakeStreamClient(chunks))
    async def run():
        out = []
        async for chunk in engine.handle_stream(
            "openai", {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}], "stream": True}):
            out.append(chunk)
        return out
    asyncio.run(run())
    recs = activitylog.activity.records()
    events = [x["event"] for x in recs]
    assert "key_selected" in events
    assert "request_success" in events
    flat = _flatten(recs)
    assert SECRET not in flat

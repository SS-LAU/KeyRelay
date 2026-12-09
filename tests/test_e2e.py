"""Milestone B Exit Gate — 真實 E2E 全鏈驗收。

唔使真 Anthropic key：用本地 mock Anthropic upstream 模擬真鏈
（proxy 會將 key.secret 擺落 `x-api-key` header 打去 upstream，
所以 mock 可以按 header 區分 Key#1 / Key#2）。

覆蓋 spec「Milestone B Exit Gate」(Phase-1b-spec.md L106–119)：
  Claude Code → 127.0.0.1:18317/v1 → Proxy Token → KeyRelay → Anthropic
  驗收：Key#1 = 🟠 RATE_LIMITED，Key#2 = 🟢 HEALTHY
  再驗：lock → proxy 503 → unlock → KeyPool rebuild → PROXY_READY → success
  加：Cross-Key Retry Isolation（invariant #2）、Idempotency Boundary（守則 #12）。

真正「用真 Claude Code 打真 Anthropic」嘅手動 gate 見 scripts/claude_code_e2e.sh
（需要你嘅真 key，本測試唔可以代勞）。
"""
import httpx
import pytest

from server import config, crypto, db
from server.proxy import engine

# 兩條假 key 嘅 secret，mock upstream 靠 x-api-key header 區分
KEY1_SECRET = "sk-ant-api03-fake11111111111111111111111111111111"
KEY2_SECRET = "sk-ant-api03-fake22222222222222222222222222222222"

VALID_MSG = {
    "id": "msg_e2e", "type": "message", "role": "assistant",
    "model": "claude-sonnet-4-0",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 3, "output_tokens": 3},
}


def _anthropic_transport(fail_secret: str | None = None, fail_status: int = 429):
    """mock Anthropic：fail_secret 對應嘅 key → fail_status，其餘 → 200。"""
    def handler(request):
        ak = request.headers.get("x-api-key", "")
        if fail_secret is not None and ak == fail_secret:
            if fail_status == 429:
                return httpx.Response(429, headers={"Retry-After": "60"},
                                      json={"error": {"type": "rate_limit_error",
                                                      "message": "rate limited"}})
            return httpx.Response(fail_status,
                                  json={"error": {"type": "server_error",
                                                  "message": "boom"}})
        return httpx.Response(200, json=VALID_MSG)
    return httpx.MockTransport(handler)


def _install_token() -> str:
    plain, h = crypto.gen_proxy_token()
    db.set_proxy_token_hash(h)
    return plain


def _unlock_with(keys: list[dict]):
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    engine.POOL.load(keys)


def _health_map() -> dict:
    return {d["key_id"]: d for d in engine.POOL.health_summary()}


@pytest.fixture
def e2e(client, monkeypatch):
    # 加速：backoff 設 0（唔影響邏輯，只省時間）
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_BASE", 0)
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_MAX", 0)
    token = _install_token()
    yield token


def test_e2e_lock_then_unlock_full_chain(client, e2e, monkeypatch):
    """Exit Gate 主場景：lock→503→unlock→PROXY_READY→Key#1 RATE_LIMITED / Key#2 HEALTHY。"""
    keys = [
        {"id": 1, "name": "key1", "provider": "anthropic", "secret": KEY1_SECRET},
        {"id": 2, "name": "key2", "provider": "anthropic", "secret": KEY2_SECRET},
    ]
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(
                            transport=_anthropic_transport(fail_secret=KEY1_SECRET, fail_status=429),
                            base_url="http://mock"))

    # (1) LOCKED + 有效 token → /v1/messages 必 503（唔係 401，確認 auth 先於 state）
    locked = client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4-0", "max_tokens": 10,
              "messages": [{"role": "user", "content": "hi"}]},
        headers={"authorization": f"Bearer {e2e}"})
    assert locked.status_code == 503, locked.text
    assert engine.proxy_ready() is False

    # (2) unlock + 載入 2 條 key → PROXY_READY
    _unlock_with(keys)
    assert engine.proxy_ready() is True

    # (3) 真·全鏈 request：key1 → 429 → cooldown → key2 → 200
    r = client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4-0", "max_tokens": 10,
              "messages": [{"role": "user", "content": "hi"}]},
        headers={"authorization": f"Bearer {e2e}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["content"][0]["text"] == "ok"

    hm = _health_map()
    assert hm[1]["health"] == "rate_limited", hm[1]      # 🟠 Key#1
    assert hm[2]["health"] == "healthy", hm[2]            # 🟢 Key#2

    # (4) cooldown 中 key1 唔會被後續 request 揀到（跨 request 隔離）
    r2 = client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4-0", "max_tokens": 10,
              "messages": [{"role": "user", "content": "again"}]},
        headers={"authorization": f"Bearer {e2e}"})
    assert r2.status_code == 200, r2.text
    hm2 = _health_map()
    assert hm2[1]["health"] == "rate_limited"   # key1 仍然 cooldown
    assert hm2[2]["health"] == "healthy"        # key2 繼續頂住


def test_e2e_proxy_ready_invariant(e2e):
    """PROXY_READY 不變式：vault UNLOCKED + pool 載咗 + 有 token 先 TRUE。"""
    assert engine.proxy_ready() is False  # clean_state 後 LOCKED

    # 有 token 但 vault LOCKED → 仍然 FALSE
    assert engine.proxy_ready() is False

    # 解鎖但 pool 空 → FALSE
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True
    engine.POOL.load([])
    assert engine.proxy_ready() is False

    # 載入 key → TRUE
    engine.POOL.load([{"id": 1, "name": "k", "provider": "anthropic", "secret": KEY1_SECRET}])
    assert engine.proxy_ready() is True


def test_e2e_anthropic_sdk_auth_header(client, e2e, monkeypatch):
    """真 Claude Code gate 前提：Anthropic SDK 用 `x-api-key` 帶 proxy token，
    proxy_guard 必須接受（同一條 token、constant-time verify），否則永遠 401。"""
    keys = [
        {"id": 1, "name": "key1", "provider": "anthropic", "secret": KEY1_SECRET},
        {"id": 2, "name": "key2", "provider": "anthropic", "secret": KEY2_SECRET},
    ]
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(
                            transport=_anthropic_transport(fail_secret=None),
                            base_url="http://mock"))
    _unlock_with(keys)

    # 只帶 x-api-key（唔帶 Authorization）→ 全鏈成功
    r = client.post(
        "/v1/messages",
        json={"model": "claude-sonnet-4-0", "max_tokens": 10,
              "messages": [{"role": "user", "content": "hi"}]},
        headers={"x-api-key": e2e})
    assert r.status_code == 200, r.text
    assert r.json()["content"][0]["text"] == "ok"


def test_e2e_cross_key_no_leak_via_health(client, e2e, monkeypatch):
    """Cross-Key Retry Isolation（invariant #2）：Key#1 嘅 cooldown state 由 request A 造成，
    request B 唔會因為 A 而 retry budget 受影響；兩條 key 嘅 health 各自獨立。"""
    keys = [
        {"id": 1, "name": "key1", "provider": "anthropic", "secret": KEY1_SECRET},
        {"id": 2, "name": "key2", "provider": "anthropic", "secret": KEY2_SECRET},
    ]
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(
                            transport=_anthropic_transport(fail_secret=KEY1_SECRET, fail_status=429),
                            base_url="http://mock"))
    _unlock_with(keys)

    # request A：key1 → 429 → cooldown
    ra = client.post("/v1/messages",
                     json={"model": "claude-sonnet-4-0", "max_tokens": 10,
                           "messages": [{"role": "user", "content": "A"}]},
                     headers={"authorization": f"Bearer {e2e}"})
    assert ra.status_code == 200

    # request A 之後：key1 rate_limited（global key state）、key2 healthy
    hm = _health_map()
    assert hm[1]["health"] == "rate_limited"
    assert hm[2]["health"] == "healthy"

    # request B（同 provider，唔同 content）：key1 仍 cooldown → 自動跳 key2 → 成功
    # B 嘅 retry budget 係 fresh（local），唔會因 A 用咗 attempt 而「冇位」
    rb = client.post("/v1/messages",
                     json={"model": "claude-sonnet-4-0", "max_tokens": 10,
                           "messages": [{"role": "user", "content": "B"}]},
                     headers={"authorization": f"Bearer {e2e}"})
    assert rb.status_code == 200
    hm2 = _health_map()
    assert hm2[1]["health"] == "rate_limited"   # A 造成嘅 cooldown 仍然存在（預期）
    assert hm2[2]["health"] == "healthy"        # B 用 key2，獨立成功


def test_e2e_idempotency_boundary(client, e2e, monkeypatch):
    """Idempotency Boundary（守則 #12）：retry ≠ exactly-once。

    兩次相同 body 嘅 client 層 retry，proxy 各自用 fresh retry budget 處理
    （冇全局 sticky counter 令第二次被 block）；key 嘅 failure_count 由多 request
    累加（key state global），但每 request 嘅 attempt 係 local、各自重置。
    """
    keys = [
        {"id": 1, "name": "key1", "provider": "anthropic", "secret": KEY1_SECRET},
        {"id": 2, "name": "key2", "provider": "anthropic", "secret": KEY2_SECRET},
    ]
    # key1 永遠 500（server_error → RETRY），key2 永遠 200
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(
                            transport=_anthropic_transport(fail_secret=KEY1_SECRET, fail_status=500),
                            base_url="http://mock"))
    _unlock_with(keys)

    body = {"model": "claude-sonnet-4-0", "max_tokens": 10,
            "messages": [{"role": "user", "content": "same"}]}
    hdr = {"authorization": f"Bearer {e2e}"}

    r1 = client.post("/v1/messages", json=body, headers=hdr)
    r2 = client.post("/v1/messages", json=body, headers=hdr)  # 相同 body = client retry
    assert r1.status_code == 200 and r2.status_code == 200

    hm = _health_map()
    # 兩次請求各自 failover key1→key2；key1 failure_count = 2（兩 request 累加）
    # key2 兩次都 success → healthy
    assert hm[1]["failure_count"] == 2, hm[1]
    assert hm[2]["health"] == "healthy", hm[2]
    assert hm[2]["success_count"] == 2, hm[2]
    # 第二次請求唔係用第一次殘餘嘅 attempt counter（否則會 attempt 用盡 → 502）
    assert r2.status_code == 200

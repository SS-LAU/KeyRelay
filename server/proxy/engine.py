"""KeyRelay 代理引擎 — 狀態機 + token 驗證 + 請求轉發。

狀態機（micro-contract #2 PROXY_READY 不變式）：
  LOCKED → UNLOCKED → PROXY_READY
  PROXY_READY iff 全部成立：
    (a) vault == UNLOCKED
    (b) pool_loaded（KeyPool 由 DEK 解密初始化）
    (c) POOL 至少有 1 條 key
    (d) proxy token hash 已存在
認證順序（docs/02-architecture §5.2）：loopback → auth(401) → state(503) → route
"""
from __future__ import annotations

import asyncio
import httpx
import time
import uuid

from .. import config
from . import provider as P
from .keypool import KeyPool, SelectionPolicy, resolve_cooldown_seconds
from . import retry
from . import activitylog as actlog

STATE = {"vault": "LOCKED", "pool_loaded": False}
POOL = KeyPool()


class ProxyError(Exception):
    def __init__(self, status: int, detail: str):
        self.status = status
        self.detail = detail
        super().__init__(detail)


# ---------------- token 驗證（micro-contract #1）----------------
def verify_proxy_token(plaintext_hex: str) -> bool:
    from .. import db, crypto
    h = db.get_proxy_token_hash()
    if not h:
        return False
    return crypto.verify_proxy_token(plaintext_hex, h)


# ---------------- 狀態機 ----------------
def proxy_ready() -> bool:
    from .. import db
    return (
        STATE["vault"] == "UNLOCKED"
        and STATE["pool_loaded"]
        and not POOL.is_empty()
        and db.get_proxy_token_hash() is not None
    )


def refresh_pool(dek: bytes):
    from .. import db
    keys = db.load_active_keys(dek)
    POOL.load(keys)
    STATE["pool_loaded"] = True


def set_unlocked():
    STATE["vault"] = "UNLOCKED"


def lock():
    POOL.clear()
    STATE["pool_loaded"] = False
    STATE["vault"] = "LOCKED"


def make_client(provider: str) -> httpx.AsyncClient:
    base = config.OPENAI_BASE_URL if provider == "openai" else config.ANTHROPIC_BASE_URL
    return httpx.AsyncClient(base_url=base, timeout=config.PROXY_TIMEOUT, verify=True)


# ---------------- B2 retry / failover 協調 ----------------
# 三權責嚴格分離：
#   KeyPool.select()        → 揀 key（唔知點解 request 失敗）
#   FailureClassifier       → 分類 action（唔解析 provider JSON）
#   RetryController         → per-request budget / stream 標記（唔知 selection 點做）
# engine 只負責將三者串起嚟，唔偷步將 failover logic 塞入 KeyPool / Provider。
SELECTION_POLICY = SelectionPolicy.ROUND_ROBIN


def _rid() -> str:
    return uuid.uuid4().hex


def _log(event: str, **fields):
    """B5：只記 metadata（key_id/provider/model/policy/status/action/category/request_id）。
    activitylog 層會強制屏蔽 secret/prompt/response（formatter 層 security boundary）。"""
    actlog.activity.record(event, **fields)


def _sse_error(status: int, detail: str) -> bytes:
    safe = str(detail).replace("\n", " ")
    return f"event: error\ndata: {status} {safe}\n\n".encode("utf-8")


async def _apply_failure(action, key, ne):
    """將 classify 結果套用到 KeyPool 全局態。只動 key state，唔動 request retry state。"""
    if action == P.FailureAction.DISABLE:
        await POOL.mark_disabled(key.id, reason="auth_error")
    elif action == P.FailureAction.COOLDOWN:
        dur = resolve_cooldown_seconds(
            ne.retry_after if (ne and ne.retry_after) else None, key.provider)
        await POOL.mark_cooldown(key.id, time.time() + dur, reason="rate_limited")
    elif action == P.FailureAction.RETRY:
        await POOL.record_failure(key.id, error=(ne.message if ne else "upstream error"))
    # NO_FAILOVER / SUCCESS → 唔罰 key


# ---------------- 請求處理 ----------------
async def handle(provider: str, incoming_body: dict, client: httpx.AsyncClient | None = None):
    """非 streaming 路徑，含 per-request retry / failover（B2）。

    流程：select key → send → classify →
      SUCCESS            → 返結果
      NO_FAILOVER(400)  → 停，唔 retry（client 錯）
      DISABLE(401/403)  → disable key，揀下一條 key 再試
      COOLDOWN(429)     → cooldown key，揀下一條 key 再試
      RETRY(5xx/timeout)→ record failure，揀下一條 key 再試
    budget 用晒（max_attempts）就停，唔會無限 loop。
    """
    adapter = P.get_adapter(provider)
    nr = adapter.parse_incoming(incoming_body)
    controller = retry.RetryController(request_id=_rid())
    classifier = P.FailureClassifier()
    last_err: ProxyError | None = None

    while controller.can_attempt():
        sel = await POOL.select(SELECTION_POLICY, provider=provider)
        if sel is None:
            # attempt==0 → 根本無 eligible key（未配置 / 全 disabled）→ 真 503
            # attempt>0  → 剩低 key 全 cooldown/disabled（failover 用晒）→ 保留上次上游錯誤狀態
            if controller.attempt == 0:
                last_err = ProxyError(503, f"no eligible key for provider {provider}")
            _log("no_eligible_key", provider=provider, request_id=controller.request_id,
                 attempt=controller.attempt)
            break
        key = sel.key
        _log("key_selected", key_id=key.id, key_name=key.name, provider=provider,
             model=nr.model, policy=SELECTION_POLICY.value, attempt=controller.attempt,
             request_id=controller.request_id)
        own = client is None
        cl = client or make_client(provider)
        try:
            path, headers, body = adapter.serialize_request(nr, key.secret)
            resp = await cl.post(path, headers=headers, json=body)
        except Exception as e:
            action = classifier.classify(None, None, e)
            await _apply_failure(action, key, None)
            controller.register_attempt()
            controller.last_action = action
            last_err = ProxyError(502, f"upstream transport error: {e}")
            _log("request_failure", key_id=key.id, key_name=key.name, provider=provider,
                 model=nr.model, status=None, action=action.value, category="transport",
                 error_type=type(e).__name__, request_id=controller.request_id)
            await asyncio.sleep(controller.backoff())
            continue
        finally:
            if own:
                await cl.aclose()

        if 200 <= resp.status_code < 300:
            await POOL.record_success(key.id)
            _log("request_success", key_id=key.id, key_name=key.name, provider=provider,
                 model=nr.model, status=resp.status_code, attempts=controller.attempt + 1,
                 request_id=controller.request_id)
            return adapter.format_response(adapter.parse_response(resp.json()))

        # failure path
        ne = adapter.normalize_error(resp.status_code, resp.text, dict(resp.headers))
        action = classifier.classify(resp.status_code, ne, None)
        await _apply_failure(action, key, ne)
        controller.register_attempt()
        controller.last_action = action
        last_err = ProxyError(resp.status_code, resp.text)
        # 只記 category（歸一化分類），絕不記 ne.message（可能含 upstream response body）
        _log("request_failure", key_id=key.id, key_name=key.name, provider=provider,
             model=nr.model, status=resp.status_code, action=action.value,
             category=ne.category if ne else "unknown", request_id=controller.request_id)
        if action == P.FailureAction.NO_FAILOVER:
            break  # client error，唔 retry
        await asyncio.sleep(controller.backoff())

    if last_err:
        raise last_err
    raise ProxyError(503, f"no eligible key for provider {provider}")


async def handle_stream(provider: str, incoming_body: dict, client: httpx.AsyncClient | None = None):
    """Streaming 路徑（B2）：SSE retry boundary。

    boundary（docs/04-proxy.md §4 / B2 review red line）：
      - 未發出任何 data（只係 connect / headers）→ 可以 retry / failover
      - 已發出第一個 data chunk（stream_started=True）→ 斷線就 terminate + error event，
        絕不透明 cross-key failover（否則 client 會收到兩段唔連貫嘅 completion）
    """
    adapter = P.get_adapter(provider)
    nr = adapter.parse_incoming(incoming_body)
    controller = retry.RetryController(request_id=_rid())
    classifier = P.FailureClassifier()
    created = client is None
    cl = client
    try:
        while controller.can_attempt():
            sel = await POOL.select(SELECTION_POLICY, provider=provider)
            if sel is None:
                _log("no_eligible_key", provider=provider, request_id=controller.request_id,
                     attempt=controller.attempt, stream=True)
                yield _sse_error(503, "no eligible key")
                return
            key = sel.key
            _log("key_selected", key_id=key.id, key_name=key.name, provider=provider,
                 model=nr.model, policy=SELECTION_POLICY.value, attempt=controller.attempt,
                 request_id=controller.request_id, stream=True)
            if cl is None:
                cl = make_client(provider)
            path, headers, body = adapter.serialize_request(nr, key.secret)
            try:
                async with cl.stream("POST", path, headers=headers, json=body) as resp:
                    if resp.status_code != 200:
                        raw = await resp.aread()
                        text = raw.decode("utf-8", "replace")
                        ne = adapter.normalize_error(resp.status_code, text, dict(resp.headers))
                        action = classifier.classify(resp.status_code, ne, None)
                        await _apply_failure(action, key, ne)
                        controller.register_attempt()
                        controller.last_action = action
                        _log("request_failure", key_id=key.id, key_name=key.name, provider=provider,
                             model=nr.model, status=resp.status_code, action=action.value,
                             category=ne.category if ne else "unknown",
                             request_id=controller.request_id, stream=True)
                        if action == P.FailureAction.NO_FAILOVER:
                            yield _sse_error(resp.status_code, text)
                            return
                        await asyncio.sleep(controller.backoff())
                        continue
                    async for chunk in resp.aiter_raw():
                        controller.mark_stream_started()
                        yield chunk
                _log("request_success", key_id=key.id, key_name=key.name, provider=provider,
                     model=nr.model, status=200, attempts=controller.attempt + 1,
                     request_id=controller.request_id, stream=True)
                return  # 整條 stream 成功收尾
            except Exception as e:
                action = classifier.classify(None, None, e)
                await _apply_failure(action, key, None)
                controller.register_attempt()
                controller.last_action = action
                category = "stream_broken" if controller.stream_started else "transport"
                _log("request_failure", key_id=key.id, key_name=key.name, provider=provider,
                     model=nr.model, status=None, action=action.value, category=category,
                     error_type=type(e).__name__, request_id=controller.request_id, stream=True)
                if controller.stream_started:
                    # 已發 data → 唔透明 failover，直接 terminate
                    yield _sse_error(502, f"stream broken after data emitted: {e}")
                    return
                await asyncio.sleep(controller.backoff())
                continue
    finally:
        if created and cl is not None:
            await cl.aclose()

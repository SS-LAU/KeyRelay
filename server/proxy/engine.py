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
import contextvars
import httpx
import json
import time
import uuid
from typing import Optional

from .. import config
from . import provider as P
from .keypool import KeyPool, SelectionPolicy, resolve_cooldown_seconds
from . import retry
from . import activitylog as actlog
from . import metrics as _metrics
from . import router as _router
from . import budget as _budget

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
    # Phase 2A: initialize smart router
    r = _router.init_router(POOL)
    _apply_selection_policy(r)


def _apply_selection_policy(rtr):
    """由 meta 讀 selection_policy 並同步去 Router + EFFECTIVE_POLICY。"""
    global EFFECTIVE_POLICY
    from .. import db
    p = SelectionPolicy.from_str(db.meta_get("selection_policy"))
    EFFECTIVE_POLICY = p
    if rtr is not None:
        rtr.policy = p


def set_selection_policy(policy_str: str):
    """runtime 切換路由策略（/api/settings PATCH 呼叫）。"""
    global EFFECTIVE_POLICY
    p = SelectionPolicy.from_str(policy_str)
    EFFECTIVE_POLICY = p
    r = _router.get_router()
    if r is not None:
        r.policy = p


def set_unlocked():
    STATE["vault"] = "UNLOCKED"


def lock():
    POOL.clear()
    STATE["pool_loaded"] = False
    STATE["vault"] = "LOCKED"
    # Phase 2A: clear router reference
    _router.router = None


def make_client(provider: str, endpoint_base_url: str = "") -> httpx.AsyncClient:
    """建立 upstream client。

    關鍵：base_url 優先用 key 自己嘅 endpoint_base_url（custom gateway / 兼容站，
    例如 hcnsec / NVIDIA NIM / intern-ai），否則先 fallback 去 config 預設。
    冇呢個 fallback 會令自訂 endpoint 被靜默忽略、請求打去 api.anthropic.com
    → upstream 用「唔屬於佢」嘅 key 自然返 403 "Request not allowed"。
    """
    base = P.resolve_upstream_base(provider, endpoint_base_url)
    # trust_env=False → 唔繼承環境 HTTP_PROXY/HTTPS_PROXY，
    # 避免用家機嘅死 proxy（如 127.0.0.1:52798）攔截上游 call（根治 demo 地雷）
    # verify 由 config.VERIFY_UPSTREAM_TLS 控制（env KEYRELAY_VERIFY_UPSTREAM_TLS）
    return httpx.AsyncClient(base_url=base, timeout=config.PROXY_TIMEOUT,
                             verify=config.VERIFY_UPSTREAM_TLS, trust_env=False)


def _compute_attempt_timeout(elapsed: float, deadline: float, base: float, buffer: float = 2.0) -> float:
    """動態超時預算（QA_ASSESSMENT_REPORT #1）。

    每次 upstream attempt 嘅 httpx timeout 取 `min(base, deadline - elapsed - buffer)`：
      - `deadline <= 0` → 冇 budget 約束，直接用 base（PROXY_TIMEOUT）
      - 剩餘唔夠一個 buffer（return <= 0）→ caller 應 fail-fast 504，
        唔好再發一次注定會被 deadline cut 嘅 upstream call
    """
    if deadline <= 0:
        return base
    return min(base, deadline - elapsed - buffer)


def _host_of_key(key) -> str:
    """由 key 嘅 endpoint_base_url 抽出 hostname（小寫、唔含 port）。

    抽唔到（endpoint 空 / 格式怪）就返空字串 → 唔套用任何 host override。
    """
    try:
        from urllib.parse import urlparse
        base = (getattr(key, "endpoint_base_url", "") or "").strip()
        if not base:
            return ""
        if "//" not in base:
            base = "https://" + base
        return (urlparse(base).hostname or "").lower()
    except Exception:
        return ""


def resolve_attempt_budget(key) -> tuple[float, float]:
    """返 (per-attempt timeout base, per-request deadline)——俾呢條 key 用。

    慢 gateway（config.TIMEOUT_BY_HOST）有自己嘅預算：hcnsec 派到嘅慢 model
    上游真係要 40–50s，用全域 30s 會喺上游仲未答完就 cut → 假 504。
    其餘 host 一律沿用全域 PROXY_TIMEOUT / PROXY_TOTAL_DEADLINE（唔拖慢全部）。
    """
    default_attempt = float(config.PROXY_TIMEOUT)
    default_deadline = float(getattr(config, "PROXY_TOTAL_DEADLINE", 0.0))
    ov = (getattr(config, "TIMEOUT_BY_HOST", {}) or {}).get(_host_of_key(key))
    if not ov:
        return default_attempt, default_deadline
    try:
        attempt = float(ov.get("attempt", default_attempt))
        deadline = float(ov.get("deadline", default_deadline))
    except (TypeError, ValueError):
        return default_attempt, default_deadline
    if attempt <= 0:
        attempt = default_attempt
    if deadline <= 0:
        deadline = default_deadline
    return attempt, deadline


def resolve_request_budget(key, current_deadline: float) -> tuple[float, float]:
    """返 (per-attempt timeout, 本 request 嘅 effective deadline)。

    語意：per-host override 嘅 deadline 係「調高」唔係「調低」。
      - 慢 gateway（hcnsec）override 140s → deadline 由全域 60s 提到 140s（解 504）。
      - override 若細過當前 deadline → 唔會令 deadline 收緊。理由：request 中途
        failover 去快 host（全域 60s）時，deadline 唔可以突然縮細，否則第二次
        attempt 未跑完就被 cut → 明明 retry 可以救返變成 504。
    """
    attempt_base, host_deadline = resolve_attempt_budget(key)
    deadline = current_deadline
    if host_deadline and host_deadline > deadline:
        deadline = host_deadline
    return attempt_base, deadline


def proxy_metrics() -> dict:
    """Expose metrics snapshot for /api/metrics endpoint (C1)."""
    return _metrics.metrics.snapshot()


def take_snapshot() -> None:
    """Persist one hourly snapshot to metrics_snapshots and prune old rows."""
    import datetime as _dt, server.db as _db
    snap = _metrics.metrics.snapshot()
    now = _dt.datetime.now(_dt.timezone.utc)
    ts_iso = now.isoformat()
    _db.write_snapshot(bucket='hourly', ts_iso=ts_iso, snap=snap)
    try:
        _db.prune_snapshots()
    except Exception:
        pass


def _extract_and_save_balance(resp_headers: dict, key_id: int,
                               model: str, provider: str) -> None:
    """從 upstream response headers 抽取 rate limit 資訊，upsert 到 key_balances 表。
    支援 OpenAI / Anthropic 格式嘅 x-ratelimit-* headers。
    靜默失敗——唔好因為餘額追蹤 error 影響代理轉發主流程。"""
    try:
        import server.db as _db
        hdrs = {k.lower(): v for k, v in resp_headers.items()}
        # OpenAI format: x-ratelimit-remaining-requests, x-ratelimit-limit-requests
        #                x-ratelimit-remaining-tokens,  x-ratelimit-limit-tokens
        #                x-ratelimit-reset-requests (unix timestamp)
        rpm_rem = _int_header(hdrs.get("x-ratelimit-remaining-requests")
                              or hdrs.get("x-ratelimit-remaining"))
        rpm_lim = _int_header(hdrs.get("x-ratelimit-limit-requests")
                              or hdrs.get("x-ratelimit-limit"))
        tpm_rem = _int_header(hdrs.get("x-ratelimit-remaining-tokens")
                              or hdrs.get("x-ratelimit-remaining-tokens"))
        tpm_lim = _int_header(hdrs.get("x-ratelimit-limit-tokens")
                              or hdrs.get("x-ratelimit-limit-tokens"))
        reset_ts = hdrs.get("x-ratelimit-reset") or hdrs.get("x-ratelimit-reset-requests") or ""
        # 計算 balance_pct（以 RPM 為主，TPM 為輔）
        if rpm_lim > 0 and rpm_rem >= 0:
            pct = round(rpm_rem / rpm_lim * 100, 1)
        elif tpm_lim > 0 and tpm_rem >= 0:
            pct = round(tpm_rem / tpm_lim * 100, 1)
        else:
            pct = 100.0  # 冇 header → 假設滿額
        # 推斷 tier（簡單 heuristic）
        tier = ""
        if "pro" in (hdrs.get("x-stainless-tier", "") or "").lower():
            tier = "PRO"
        elif "ultra" in (hdrs.get("x-stainless-tier", "") or "").lower():
            tier = "ULTRA"
        elif rpm_lim <= 50:
            tier = "FREE"
        else:
            tier = ""  # 未知
        _db.upsert_balance(
            key_id=key_id, model=model, provider=provider,
            rpm_remaining=rpm_rem, rpm_limit=rpm_lim,
            tpm_remaining=tpm_rem, tpm_limit=tpm_lim,
            reset_at=reset_ts, balance_pct=pct, tier=tier,
        )
    except Exception:
        pass  # 靜默：餘額追蹤唔可以搞垮代理


def _int_header(v: str | None) -> int:
    """安全轉 header value → int，失敗返 -1。"""
    if v is None:
        return -1
    try:
        return int(v)
    except (ValueError, TypeError):
        return -1


# ---------------- B2 retry / failover 協調 ----------------
# 三權責嚴格分離：
#   KeyPool.select()        → 揀 key（唔知點解 request 失敗）
#   FailureClassifier       → 分類 action（唔解析 provider JSON）
#   RetryController         → per-request budget / stream 標記（唔知 selection 點做）
# engine 只負責將三者串起嚟，唔偷步將 failover logic 塞入 KeyPool / Provider。
SELECTION_POLICY = SelectionPolicy.ROUND_ROBIN
EFFECTIVE_POLICY = SelectionPolicy.ROUND_ROBIN   # runtime 實際生效嘅策略（由 meta / PATCH 更新）


def _rid() -> str:
    return uuid.uuid4().hex


def _tokens_from(adapter, nr, resp_json):
    """Extract usage/tokens from upstream JSON (no parse_response contract change)."""
    try:
        parsed = adapter.parse_response(resp_json)
    except Exception:
        return None
    if not parsed or not getattr(parsed, "usage", None):
        return None
    u = parsed.usage
    return {
        "prompt_tokens": u.get("prompt_tokens") or u.get("input_tokens") or 0,
        "completion_tokens": u.get("completion_tokens") or u.get("output_tokens") or 0,
        "total_tokens": (u.get("total_tokens") or ((u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0))),
    }


def _cost_for(model: str, usage: dict | None) -> float:
    """估算 cost（USD）。usage 缺 → 0。"""
    if not usage:
        return 0.0
    pt = usage.get("prompt_tokens") or 0
    ct = usage.get("completion_tokens") or 0
    return _router.estimate_cost(model, pt, ct)


def _cost_for_cred(cred_key: str, model: str, usage: dict | None) -> float:
    """per-cred pricing-aware cost。cred_key 慣例用 str(cred_id)。
    唔打 _router._CRED_PRICING 入面嘅 cred（少數 default）→ fallback 返 _cost_for()。
    """
    if not usage:
        return 0.0
    pt = usage.get("prompt_tokens") or 0
    ct = usage.get("completion_tokens") or 0
    return _router.estimate_cost_cred(cred_key, model, pt, ct)


def _usage_from_sse(raw_text: str, provider: str) -> dict | None:
    """從 streaming SSE 文本抽最終 usage（OpenAI / Anthropic / Google 三種格式）。

    返回 Normalized token dict（prompt/completion/total）；搵唔到 → None
    （當作 0 cost，唔會令 dashboard 爆）。cross-provider buffer 路徑嘅 upstream
    係 JSON（非 SSE），同一個 helper 也適用。
    """
    prompt = completion = 0
    seen = False
    for evt in raw_text.split("\n\n"):
        for line in evt.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:"):].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            # OpenAI / Custom / Google：usage 喺 data payload 嘅 usage 欄
            # ⚠️ 取「最後見到」嗰個，唔可以累加：部分 provider（SiliconFlow 等）
            # 每個 chunk 都帶 usage 且係 cumulative，累加會爆；最後 chunk 先係最終總數。
            u = obj.get("usage")
            if isinstance(u, dict):
                seen = True
                prompt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
                completion = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
            # Anthropic message_start：message.usage.input_tokens（prompt）
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                seen = True
                prompt = int(msg["usage"].get("input_tokens") or 0)
            # Anthropic message_delta：usage.output_tokens（completion）；取最後值
            if obj.get("type") == "message_delta" and isinstance(obj.get("usage"), dict):
                seen = True
                completion = int(obj["usage"].get("output_tokens") or 0)
    if not seen:
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


async def _charge_budget(key_id: int, cost_usd: float) -> None:
    """Phase 2C-2：扣 budget，超額即 auto-disable + log 警告。"""
    if cost_usd <= 0:
        return
    exceeded, spent, limit = _budget.tracker.charge(key_id, cost_usd)
    if exceeded:
        await POOL.mark_disabled(key_id, reason="budget_exceeded")
        _log("budget_exceeded", key_id=key_id, spent_usd=spent, limit_usd=limit,
             action="auto_disable")

# Phase 2 後段：per-agent 歸因 — contextvar 綁 agent_id 入成個 request 嘅 _log
# （async task-scoped，唔會漏去其他並發 request；每 request 係獨立 task，context 隔離）。
_AGENT_ID_CTX = contextvars.ContextVar("keyrelay_agent_id", default=None)


def _log(event: str, **fields):
    """B5：只記 metadata（key_id/provider/model/policy/status/action/category/request_id）。
    activitylog 層會強制屏蔽 secret/prompt/response（formatter 層 security boundary）。"""
    aid = _AGENT_ID_CTX.get()
    if aid is not None:
        fields.setdefault("agent_id", aid)
    actlog.activity.record(event, **fields)
    # Phase 3：同步寫入 events 表（bounded ring buffer，最多 1000 條）
    try:
        from .. import db
        db.append_event(
            ts=round(time.time(), 3),
            event=event,
            key_id=fields.get("key_id"),
            provider=fields.get("provider"),
            model=fields.get("model"),
            status=fields.get("status"),
            category=fields.get("category"),
            agent_id=aid,
        )
    except Exception as _e:
        # 唔好因為寫 log 而影響 request；debug 用 print（可被 pytest caplog 捕獲）
        import sys as _sys
        print(f"[events] append failed: {_e}", file=_sys.stderr, flush=True)


def _sse_error(status: int, detail: str) -> bytes:
    safe = str(detail).replace("\n", " ")
    return f"event: error\ndata: {status} {safe}\n\n".encode("utf-8")


def _buffered_sse(raw_text: str, out_adapter, in_adapter, model: str) -> bytes:
    """跨 provider fallback：將整條 upstream 回應 buffer 落嚟，轉碼成 client（in_adapter）
    格式嘅單一 SSE 完結事件。咁樣 OpenAI client 唔會收到 Anthropic 嘅 SSE 格式。"""
    import json
    try:
        data = json.loads(raw_text)
        nr = out_adapter.parse_response(data)
        fr = in_adapter.format_response(nr)
    except Exception:
        fr = {"error": "fallback stream parse failed"}
    out = f"data: {json.dumps(fr, ensure_ascii=False)}\n\n".encode("utf-8")
    out += b"data: [DONE]\n\n"
    return out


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
async def handle(provider: str, incoming_body: dict, client: httpx.AsyncClient | None = None, agent_id: Optional[int] = None):
    """非 streaming 路徑，含 per-request retry / failover（B2）+ Smart Routing（Phase 2A/2B）。

    adapter 三權責（cross-provider fallback 必須）：
      in_adapter  = route provider（client 講咩格式）→ parse_incoming / format_response
      out_adapter = routed provider（實際 call 邊個 upstream）→ serialize_request /
                    parse_response / normalize_error
    咁樣 client 永遠收 OpenAI-compatible（或佢原本 hit 嘅格式），內部可以 fallback 去
    唔同 provider 而唔爆格式。

    流程：router.select_model_and_key() → send → classify →
      SUCCESS            → 返結果
      NO_FAILOVER(400)  → 停，唔 retry（client 錯）
      DISABLE(401/403)  → disable key，揀下一條 key 再試
      COOLDOWN(429)     → cooldown key，揀下一條 key 再試
      RETRY(5xx/timeout)→ record failure，揀下一條 key 再試
    budget 用晒（max_attempts）就停，唔會無限 loop。
    """
    from .. import db
    _AGENT_ID_CTX.set(agent_id)
    in_adapter = P.get_adapter(provider)
    nr = in_adapter.parse_incoming(incoming_body)
    controller = retry.RetryController(request_id=_rid())
    classifier = P.FailureClassifier()
    last_err: ProxyError | None = None
    _t0 = time.perf_counter()
    # Phase 6：總體 deadline——橫跨所有 attempts + backoff，預防 PROXY_TIMEOUT × MAX_ATTEMPTS 級聯 hang。
    _t0_total = _t0
    _total_deadline = getattr(config, "PROXY_TOTAL_DEADLINE", 0.0)

    # Phase 2A: track failed key IDs for cross-provider fallback
    failed_key_ids: set[str] = set()
    # Phase 2A: determine requested model (default to provider's default if not specified)
    requested_model = nr.model or "auto"
    task_type = "reasoning" if "o1" in requested_model or "o3" in requested_model or "o4" in requested_model else "chat"

    while controller.can_attempt():
        # Phase 2A: use Router for model+key selection
        # （timeout 預算要喺揀咗 key 之後先計 —— 慢 gateway 有自己嘅預算，見 resolve_attempt_budget）
        rtr = _router.get_router()
        if rtr is None:
            # fallback to legacy behavior if router not initialized
            sel = await POOL.select(SELECTION_POLICY, provider=provider)
            if sel is None:
                if controller.attempt == 0:
                    last_err = ProxyError(503, f"no eligible key for provider {provider}")
                _log("no_eligible_key", provider=provider, request_id=controller.request_id,
                     attempt=controller.attempt)
                break
            key = sel.key
            selected_model = nr.model
            selected_provider = provider
            is_fallback = False
            reason = "legacy"
        else:
            decision = rtr.select_model_and_key(
                requested_model=requested_model,
                task_type=task_type,
                preferred_provider=provider,
                exclude_key_ids=failed_key_ids,
            )
            if decision is None:
                if controller.attempt == 0:
                    last_err = ProxyError(503, f"no eligible key for model {requested_model}")
                _log("no_eligible_key", provider=provider, request_id=controller.request_id,
                     attempt=controller.attempt, requested_model=requested_model)
                break
            key = decision.selected_key
            selected_model = decision.selected_model
            selected_provider = decision.provider
            is_fallback = decision.is_fallback
            reason = decision.reason

            # Update the normalized request with the selected model
            nr.model = selected_model

        # Phase 6：總體 deadline + 動態超時預算（QA_ASSESSMENT_REPORT #1）
        # 喺「揀咗 key 之後」先計：慢 gateway（例如 hcnsec）有自己嘅 attempt/deadline 預算，
        # 全域 30s/60s 對佢嚟講太短 → 上游真係要 40–50s 就被我哋 cut 咗（假 504）。
        # 語意：
        #   attempt  = 該 host 嘅 per-attempt timeout 上限（無 override = 全域 PROXY_TIMEOUT）
        #   deadline = 該 host 嘅 per-request 總 deadline override（只會「調高」唔會「調低」，
        #              令 mid-request failover 去快 host 時唔會突然收緊）
        _attempt_base, _total_deadline = resolve_request_budget(key, _total_deadline)
        if _total_deadline > 0:
            _elapsed = time.perf_counter() - _t0_total
            if _elapsed > _total_deadline:
                last_err = ProxyError(504, f"total deadline {_total_deadline}s exceeded")
                _log("total_deadline_exceeded", request_id=controller.request_id,
                     attempt=controller.attempt, elapsed_ms=round(_elapsed * 1000, 2),
                     deadline_s=_total_deadline)
                break
            _attempt_timeout = _compute_attempt_timeout(_elapsed, _total_deadline, _attempt_base)
            if _attempt_timeout <= 0:
                last_err = ProxyError(504, "deadline budget exhausted: "
                                           f"{(_total_deadline - _elapsed):.1f}s left < 2s buffer")
                _log("deadline_budget_exhausted", request_id=controller.request_id,
                     attempt=controller.attempt,
                     remaining_ms=round((_total_deadline - _elapsed) * 1000, 2))
                break
        else:
            _attempt_timeout = _attempt_base

        # out_adapter = 實際 upstream 嘅 adapter（cross-provider fallback 時唔等於 in_adapter）
        out_adapter = P.get_adapter(selected_provider)

        _log("key_selected", key_id=key.id, key_name=key.name, provider=selected_provider,
             model=selected_model, policy=(rtr.policy.value if rtr is not None else SELECTION_POLICY.value), attempt=controller.attempt,
             request_id=controller.request_id, fallback=is_fallback, fallback_reason=reason)
        own = client is None
        cl = client or make_client(selected_provider, getattr(key, "endpoint_base_url", "") or "")
        try:
            path, headers, body = out_adapter.serialize_request(nr, key.secret)
            if agent_id is not None:
                ag = db.get_agent(agent_id)
                if ag:
                    headers["X-KeyRelay-Agent"] = ag["name"]  # 強制 overwrite，防 client spoof
            resp = await cl.post(path, headers=headers, json=body, timeout=_attempt_timeout)
        except Exception as e:
            action = classifier.classify(None, None, e)
            await _apply_failure(action, key, None)
            controller.register_attempt()
            controller.last_action = action
            last_err = ProxyError(502, f"upstream transport error: {e}")
            dur = (time.perf_counter() - _t0) * 1000
            _metrics.metrics.record(key_id=key.id, key_name=key.name, provider=selected_provider,
                                     status=None, duration_ms=dur, failure_category="transport")
            _log("request_failure", key_id=key.id, key_name=key.name, provider=selected_provider,
                 model=selected_model, status=None, action=action.value, category="transport",
                 error_type=type(e).__name__, request_id=controller.request_id, fallback=is_fallback)
            failed_key_ids.add(key.id)
            await asyncio.sleep(controller.backoff())
            continue
        finally:
            if own:
                await cl.aclose()

        # 防禦：上游 200 但 body 非 JSON（空 body / HTML error page）唔可以令成個
        # proxy 炸 500。但亦都唔可以直接 raise —— 直接 raise 會繞過 failure path，
        # 令 record_failure / cooldown / request_failure log 全部唔記，dashboard 就會
        # 誤報 healthy（實際每個 request 都 502）。改為：body 壞就合成 502 上游錯誤，
        # 行同一般上游錯誤一樣嘅記帳 + cooldown + 跨 key failover。
        body_ok = True
        _bad_body = ""

        if 200 <= resp.status_code < 300:
            try:
                _raw = resp.json()
            except Exception:
                body_ok = False
                _raw = None
                _bad_body = (f"upstream returned non-JSON body on HTTP {resp.status_code} "
                             f"(provider={selected_provider}, model={selected_model})")

            if body_ok:
                await POOL.record_success(key.id)
                dur = (time.perf_counter() - _t0) * 1000
                usage = _tokens_from(out_adapter, nr, _raw)
                cost = _cost_for(selected_model, usage)
                _metrics.metrics.record(key_id=key.id, key_name=key.name, provider=selected_provider,
                                        status=resp.status_code, duration_ms=dur, tokens=usage,
                                        cost_usd=cost)
                _log("request_success", key_id=key.id, key_name=key.name, provider=selected_provider,
                     model=selected_model, status=resp.status_code, attempts=controller.attempt + 1,
                     request_id=controller.request_id, latency_ms=round(dur, 2), fallback=is_fallback,
                     cost_usd=round(cost, 6))
                # Phase 2C-2: 扣 budget，超額即 auto-disable
                await _charge_budget(key.id, cost)
                # Phase 2F: 抽取 rate limit headers → 餘額追蹤
                _extract_and_save_balance(dict(resp.headers), key.id, selected_model, selected_provider)
                return in_adapter.format_response(out_adapter.parse_response(_raw))
            # body 壞 → 唔 return，掉落下面 failure path（err_status = 502）

        # failure path
        # 上游 200 但 body 壞 → err_status=502（行正常失敗記帳 + failover）；
        # 其餘情況沿用真實 upstream status。
        err_status = 502 if not body_ok else resp.status_code
        err_text = _bad_body if not body_ok else resp.text
        ne = out_adapter.normalize_error(err_status, err_text, dict(resp.headers))
        action = classifier.classify(err_status, ne, None)
        await _apply_failure(action, key, ne)
        controller.register_attempt()
        controller.last_action = action
        last_err = ProxyError(err_status, err_text)
        dur = (time.perf_counter() - _t0) * 1000
        _metrics.metrics.record(key_id=key.id, key_name=key.name, provider=selected_provider,
                                status=err_status, duration_ms=dur,
                                failure_category=ne.category if ne else "unknown")
        # 只記 category（歸一化分類），絕不記 ne.message（可能含 upstream response body）
        _log("request_failure", key_id=key.id, key_name=key.name, provider=selected_provider,
                         model=selected_model, status=err_status, action=action.value,
                         category=ne.category if ne else "unknown", request_id=controller.request_id,
                         latency_ms=round(dur, 2), fallback=is_fallback)
        if action == P.FailureAction.NO_FAILOVER:
            break  # client error，唔 retry
        failed_key_ids.add(key.id)
        await asyncio.sleep(controller.backoff())

    if last_err:
        raise last_err
    raise ProxyError(503, f"no eligible key for provider {provider}")


async def handle_stream(provider: str, incoming_body: dict, client: httpx.AsyncClient | None = None, agent_id: Optional[int] = None):
    """Streaming 路徑（B2）：SSE retry boundary + Smart Routing（Phase 2A/2B）。

    boundary（docs/04-proxy.md §4 / B2 review red line）：
      - 未發出任何 data（只係 connect / headers）→ 可以 retry / failover
      - 已發出第一個 data chunk（stream_started=True）→ 斷線就 terminate + error event，
        絕不透明 cross-key failover（否則 client 會收到兩段唔連貫嘅 completion）

    cross-provider fallback（2B）：
      - 同 provider → raw SSE passthrough（格式一致）
      - 跨 provider → 整條 buffer 落嚟，轉碼成 in_adapter（client）格式嘅單一 SSE 完結，
        唔會夾雜唔同 provider 嘅 SSE 格式
    """
    from .. import db
    _AGENT_ID_CTX.set(agent_id)
    in_adapter = P.get_adapter(provider)
    nr = in_adapter.parse_incoming(incoming_body)
    controller = retry.RetryController(request_id=_rid())
    classifier = P.FailureClassifier()
    created = client is None
    cl = client
    _t0 = time.perf_counter()
    _total_deadline = getattr(config, "PROXY_TOTAL_DEADLINE", 0.0)

    # Phase 2A: track failed key IDs for cross-provider fallback
    failed_key_ids: set[str] = set()
    requested_model = nr.model or "auto"
    task_type = "reasoning" if "o1" in requested_model or "o3" in requested_model or "o4" in requested_model else "chat"

    try:
        while controller.can_attempt():
            # Phase 2A: use Router for model+key selection
            # （timeout 預算要喺揀咗 key 之後先計 —— 慢 gateway 有自己嘅預算，見 resolve_attempt_budget）
            rtr = _router.get_router()
            if rtr is None:
                # fallback to legacy behavior if router not initialized
                sel = await POOL.select(SELECTION_POLICY, provider=provider)
                if sel is None:
                    _log("no_eligible_key", provider=provider, request_id=controller.request_id,
                         attempt=controller.attempt, stream=True)
                    yield _sse_error(503, "no eligible key")
                    return
                key = sel.key
                selected_model = nr.model
                selected_provider = provider
                is_fallback = False
                reason = "legacy"
            else:
                decision = rtr.select_model_and_key(
                    requested_model=requested_model,
                    task_type=task_type,
                    preferred_provider=provider,
                    exclude_key_ids=failed_key_ids,
                )
                if decision is None:
                    _log("no_eligible_key", provider=provider, request_id=controller.request_id,
                         attempt=controller.attempt, stream=True, requested_model=requested_model)
                    yield _sse_error(503, f"no eligible key for model {requested_model}")
                    return
                key = decision.selected_key
                selected_model = decision.selected_model
                selected_provider = decision.provider
                is_fallback = decision.is_fallback
                reason = decision.reason

                # Update the normalized request with the selected model
                nr.model = selected_model

            # Phase 6：總體 deadline + 動態超時預算（與 handle() 同款；SSE 一經開流就唔會中途切 key，
            # 所以 budget 只影響「未開流前」嘅 attempt 選擇；開流後交由 per-attempt timeout 兜底）。
            # 喺「揀咗 key 之後」先計：慢 gateway（例如 hcnsec）有自己嘅 attempt/deadline 預算，
            # 全域 30s/60s 對佢嚟講太短 → 上游真係要 40–50s 就被我哋 cut 咗（假 504）。
            _attempt_base, _total_deadline = resolve_request_budget(key, _total_deadline)
            if _total_deadline > 0:
                _elapsed = time.perf_counter() - _t0
                if _elapsed > _total_deadline:
                    yield _sse_error(504, f"total deadline {_total_deadline}s exceeded")
                    return
                _attempt_timeout = _compute_attempt_timeout(_elapsed, _total_deadline, _attempt_base)
                if _attempt_timeout <= 0:
                    yield _sse_error(504, "deadline budget exhausted")
                    return
            else:
                _attempt_timeout = _attempt_base

            # out_adapter = 實際 upstream 嘅 adapter
            out_adapter = P.get_adapter(selected_provider)
            cross_provider = (selected_provider != provider)

            _log("key_selected", key_id=key.id, key_name=key.name, provider=selected_provider,
                 model=selected_model, policy=(rtr.policy.value if rtr is not None else SELECTION_POLICY.value), attempt=controller.attempt,
                 request_id=controller.request_id, stream=True, fallback=is_fallback, fallback_reason=reason)
            if cl is None:
                cl = make_client(selected_provider, getattr(key, "endpoint_base_url", "") or "")
            path, headers, body = out_adapter.serialize_request(nr, key.secret)
            if agent_id is not None:
                ag = db.get_agent(agent_id)
                if ag:
                    headers["X-KeyRelay-Agent"] = ag["name"]  # 強制 overwrite，防 client spoof
            try:
                async with cl.stream("POST", path, headers=headers, json=body, timeout=_attempt_timeout) as resp:
                    if resp.status_code != 200:
                        raw = await resp.aread()
                        text = raw.decode("utf-8", "replace")
                        ne = out_adapter.normalize_error(resp.status_code, text, dict(resp.headers))
                        action = classifier.classify(resp.status_code, ne, None)
                        await _apply_failure(action, key, ne)
                        controller.register_attempt()
                        controller.last_action = action
                        dur = (time.perf_counter() - _t0) * 1000
                        _metrics.metrics.record(key_id=key.id, key_name=key.name, provider=selected_provider,
                                                 status=resp.status_code, duration_ms=dur,
                                                 failure_category=ne.category if ne else "unknown")
                        _log("request_failure", key_id=key.id, key_name=key.name, provider=selected_provider,
                             model=selected_model, status=resp.status_code, action=action.value,
                             category=ne.category if ne else "unknown",
                             request_id=controller.request_id, stream=True, latency_ms=round(dur, 2),
                             fallback=is_fallback)
                        if action == P.FailureAction.NO_FAILOVER:
                            yield _sse_error(resp.status_code, text)
                            return
                        failed_key_ids.add(key.id)
                        await asyncio.sleep(controller.backoff())
                        continue
                    usage: dict | None = None
                    if cross_provider:
                        # 跨 provider → buffer + 轉碼成 client 格式嘅單一 SSE
                        raw = await resp.aread()
                        text = raw.decode("utf-8", "replace")
                        controller.mark_stream_started()  # 我哋自己控制 output stream
                        yield _buffered_sse(text, out_adapter, in_adapter, selected_model)
                        # 跨 provider：upstream 係 JSON（非 SSE），直接抽 usage
                        usage = _usage_from_sse(text, selected_provider)
                    else:
                        # 同 provider → 讀完整 body 後按 SSE event 邊界 emit
                        # （避免 aiter_raw 喺 generator + framework 雙重 consume 嘅 StreamConsumed bug；
                        #  同時 buffer 落嚟抽 usage）
                        raw = await resp.aread()
                        text = raw.decode("utf-8", "replace")
                        controller.mark_stream_started()
                        for evt in text.split("\n\n"):
                            evt = evt.strip()
                            if not evt:
                                continue
                            yield (evt + "\n\n").encode("utf-8")
                        usage = _usage_from_sse(text, selected_provider)
                dur = (time.perf_counter() - _t0) * 1000
                cost = _cost_for(selected_model, usage)
                _metrics.metrics.record(key_id=key.id, key_name=key.name, provider=selected_provider,
                                         status=200, duration_ms=dur, tokens=usage, cost_usd=cost)
                _log("request_success", key_id=key.id, key_name=key.name, provider=selected_provider,
                     model=selected_model, status=200, attempts=controller.attempt + 1,
                     request_id=controller.request_id, stream=True, latency_ms=round(dur, 2),
                     fallback=is_fallback, cost_usd=round(cost, 6))
                # Phase 2C-2: streaming 成功都要扣 budget
                await _charge_budget(key.id, cost)
                # Phase 2F: 抽取 rate limit headers → 餘額追蹤
                try:
                    _extract_and_save_balance(dict(resp.headers), key.id, selected_model, selected_provider)
                except Exception:
                    pass  # streaming path resp 可能已被 consume
                return  # 整條 stream 成功收尾
            except Exception as e:
                action = classifier.classify(None, None, e)
                await _apply_failure(action, key, None)
                controller.register_attempt()
                controller.last_action = action
                dur = (time.perf_counter() - _t0) * 1000
                _metrics.metrics.record(key_id=key.id, key_name=key.name, provider=selected_provider,
                                         status=None, duration_ms=dur, failure_category="transport")
                category = "stream_broken" if controller.stream_started else "transport"
                _log("request_failure", key_id=key.id, key_name=key.name, provider=selected_provider,
                     model=selected_model, status=None, action=action.value, category=category,
                     error_type=type(e).__name__, request_id=controller.request_id, stream=True,
                     latency_ms=round(dur, 2), fallback=is_fallback)
                if controller.stream_started:
                    # 已發 data → 唔透明 failover，直接 terminate
                    yield _sse_error(502, f"stream broken after data emitted: {e}")
                    return
                failed_key_ids.add(key.id)
                await asyncio.sleep(controller.backoff())
                continue
    finally:
        if created and cl is not None:
            await cl.aclose()

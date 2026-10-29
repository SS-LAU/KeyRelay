"""Provider 抽象（normalized adapter）— micro-contract #4 對應 docs/04-proxy.md §1。

設計：Client Protocol → ProviderAdapter.parse_incoming → NormalizedRequest
      → ProviderAdapter.serialize_request → provider-specific upstream
      → ProviderAdapter.parse_response → NormalizedResponse
      → ProviderAdapter.format_response → client protocol

所有 provider 協議細節封喺各自 adapter 內，KeyRelay routing/failover 永遠只操作
NormalizedRequest / NormalizedResponse，唔可以出現 if provider=="openai" 嘅分支。
"""
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from .. import config


# ---------------- normalized 內部 schema ----------------
@dataclass
class NormalizedRequest:
    model: str
    messages: list
    stream: bool = False
    max_tokens: int = 1024
    temperature: float = 1.0
    extra: dict = field(default_factory=dict)


@dataclass
class NormalizedResponse:
    text: str
    model: str
    usage: Optional[dict] = None
    finish_reason: Optional[str] = None
    raw: dict = field(default_factory=dict)


# ---------------- FailureClassifier（canonical = docs/04-proxy.md §3）----------------
class FailureAction(Enum):
    SUCCESS = "success"        # 2xx → 成功，唔可以當 retry（F37：舊版 2xx→RETRY 會令 B2 failover 重試成功請求）
    DISABLE = "disable"        # 401 / 403 → key 無效，disable
    COOLDOWN = "cooldown"      # 429 → rate limit，cooldown（唔當死 key）
    NO_FAILOVER = "no_failover"  # 400 / 404 → client 錯（壞 model / 壞 path），唔 failover 亦唔 disable
    RETRY = "retry"            # 408 / 5xx / timeout / network → retry


# 向後兼容（舊 test / 引用）
FailureClass = FailureAction


# Provider 己方將 raw upstream error → NormalizedError（唔關 classifier 事）
@dataclass
class NormalizedError:
    status: int
    category: str = ""          # success / auth_error / rate_limit / client_error / server_error / unknown
    message: str = ""
    retry_after: Optional[float] = None   # 由 Provider adapter 從 Retry-After / provider metadata 抽


def _category_for_status(status: int) -> str:
    if 200 <= status < 300:
        return "success"
    if status in (401, 403):
        return "auth_error"
    if status == 429:
        return "rate_limit"
    if status in (400, 404, 405, 422):
        return "client_error"
    if status in (408, 500, 502, 503, 504):
        return "server_error"
    return "unknown"


class FailureClassifier:
    """canonical = docs/04-proxy.md §3。

    只食 (status_code / NormalizedError / exception)，**絕對唔解析 provider JSON**。
    Provider 負責將 raw upstream error → NormalizedError（見 ProviderAdapter.normalize_error），
    故此 generic classifier 唔使、亦唔應該讀 OpenAI / Anthropic 嘅回應 body。
    """
    @staticmethod
    def classify(status_code: Optional[int] = None,
                 provider_error: Optional[NormalizedError] = None,
                 exception: Optional[Exception] = None) -> FailureAction:
        # 1) exception（network / timeout / connect）→ RETRY（transport 問題，唔係 key 問題）
        if exception is not None:
            return FailureAction.RETRY
        # 2) 優先用 provider_error.status（Provider 已歸一化；含 retry_after metadata）
        if provider_error is not None:
            status_code = provider_error.status
        if status_code is None:
            return FailureAction.RETRY
        # 3) status-based（與 classify_status 完全一致）
        if 200 <= status_code < 300:
            return FailureAction.SUCCESS
        if status_code in (401, 403):
            return FailureAction.DISABLE
        if status_code == 429:
            return FailureAction.COOLDOWN
        if status_code in (400, 404):
            return FailureAction.NO_FAILOVER
        if status_code in (408, 500, 502, 503):
            return FailureAction.RETRY
        # 其他未分類 → 保守 RETRY（唔誤 disable、唔當成功）
        return FailureAction.RETRY


def classify_status(status: int) -> FailureAction:
    # 向後兼容：保持 callable；內部 delegate 去 FailureClassifier
    return FailureClassifier.classify(status)


# ---------------- adapter 基底 ----------------
class ProviderAdapter(abc.ABC):
    name: str

    @abc.abstractmethod
    def auth_header(self, secret: str) -> dict:
        ...

    @abc.abstractmethod
    def parse_incoming(self, body: dict) -> NormalizedRequest:
        """Client protocol → NormalizedRequest。"""

    @abc.abstractmethod
    def serialize_request(self, nr: NormalizedRequest, secret: str) -> tuple[str, dict, dict]:
        """NormalizedRequest → (path, headers, json_body) for upstream。"""

    @abc.abstractmethod
    def parse_response(self, raw: dict) -> NormalizedResponse:
        """upstream JSON → NormalizedResponse。"""

    @abc.abstractmethod
    def format_response(self, nr: NormalizedResponse) -> dict:
        """NormalizedResponse → client protocol dict。"""

    def normalize_error(self, status: int, body, headers=None) -> "NormalizedError":
        # Provider 自負 raw → NormalizedError；generic classifier 唔解析 body。
        # cooldown 時長來源（B2/B3）：Retry-After header → provider metadata（override）→ config DEFAULT。
        retry_after = None
        if headers is not None:
            ra = headers.get("Retry-After") if hasattr(headers, "get") else None
            if ra is not None:
                try:
                    retry_after = float(ra)
                except (TypeError, ValueError):
                    retry_after = None
        msg = ""
        if body:
            try:
                msg = str(body)[:200]
            except Exception:
                msg = ""
        return NormalizedError(
            status=status,
            category=_category_for_status(status),
            message=msg,
            retry_after=retry_after,
        )

    @abc.abstractmethod
    def default_models(self) -> list[str]:
        ...

    async def health_check(self, secret: str, base_url: str, client: "httpx.AsyncClient | None" = None):
        # Milestone A 先用輕量探測；完整 health 喺 B7。返回 dict。client 可注入（測試用）。
        import httpx
        import server.config as _cfg
        path, headers, _ = self.serialize_request(
            NormalizedRequest(model=self.default_models()[0], messages=[{"role": "user", "content": "hi"}]),
            secret,
        )
        own = client is None
        c = client or httpx.AsyncClient(base_url=base_url, timeout=8,
                                        verify=_cfg.VERIFY_UPSTREAM_TLS, trust_env=False)
        try:
            r = await c.post(path, headers=headers, json={"model": self.default_models()[0],
                                                         "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1})
            # ⚠️ 唔可以淨係睇 status code：部分 gateway（例如 hcnsec）會喺上游 200
            # 但 body 係空 / HTML error page。咁樣會被誤判為 healthy，但實際每個
            # request 都 502（2026-10-29 實測）。所以要驗 body 係唔係真嘅 JSON 回應。
            body_err = ""
            body_ok = True
            try:
                payload = r.json()
            except Exception:
                body_ok = False
                body_err = "upstream 200 但 body 非 JSON（空 body / HTML error page）"
            else:
                if not isinstance(payload, dict):
                    body_ok = False
                    body_err = "upstream 200 但 body 唔係 JSON object"
                elif payload.get("error"):
                    body_ok = False
                    body_err = "upstream 200 但 body 載住 error"

            if r.status_code != 200:
                return {"status": "degraded", "status_code": r.status_code,
                        "error": body_err or f"HTTP {r.status_code}"}
            if not body_ok:
                return {"status": "degraded", "status_code": r.status_code, "error": body_err}
            return {"status": "healthy", "status_code": r.status_code}
        except Exception as e:
            return {"status": "unknown", "error": str(e)}
        finally:
            if own:
                await c.aclose()


def _inject_stream_usage(body: dict, nr: NormalizedRequest) -> dict:
    """OpenAI-compatible streaming 要顯式要 usage，最尾 chunk 先會帶 usage；
    否則 streaming cost 收唔到（2C-1 缺口）。尊重 client 已落嘅 stream_options。

    Anthropic 唔使（usage 本身就喺 message_start / message_delta 事件），
    故此 helper 只由 OpenAI / Custom adapter 喺 streaming 時 call。
    """
    if nr.stream:
        so = dict(nr.extra.get("stream_options") or {})
        so["include_usage"] = True
        body["stream_options"] = so
    return body


# ---------------- OpenAI-compatible adapter ----------------
class OpenAIAdapter(ProviderAdapter):
    name = "openai"

    def auth_header(self, secret: str) -> dict:
        return {"Authorization": f"Bearer {secret}"}

    def parse_incoming(self, body: dict) -> NormalizedRequest:
        return NormalizedRequest(
            model=body.get("model", ""),
            messages=body.get("messages", []),
            stream=bool(body.get("stream", False)),
            max_tokens=int(body.get("max_tokens") or body.get("max_completion_tokens") or 1024),
            temperature=float(body.get("temperature", 1.0)),
            extra={k: v for k, v in body.items()
                   if k not in ("model", "messages", "stream", "max_tokens", "max_completion_tokens", "temperature")},
        )

    def serialize_request(self, nr: NormalizedRequest, secret: str) -> tuple[str, dict, dict]:
        headers = self.auth_header(secret)
        headers["Content-Type"] = "application/json"
        body = {
            "model": nr.model,
            "messages": nr.messages,
            "stream": nr.stream,
            "max_tokens": nr.max_tokens,
            "temperature": nr.temperature,
            **nr.extra,
        }
        return "/chat/completions", headers, _inject_stream_usage(body, nr)

    def parse_response(self, raw: dict) -> NormalizedResponse:
        try:
            text = raw["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            text = ""
        return NormalizedResponse(
            text=text or "",
            model=raw.get("model", ""),
            usage=raw.get("usage"),
            finish_reason=(raw.get("choices") or [{}])[0].get("finish_reason"),
            raw=raw,
        )

    def format_response(self, nr: NormalizedResponse) -> dict:
        return {
            "id": "kv-" + nr.model,
            "object": "chat.completion",
            "model": nr.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": nr.text},
                "finish_reason": nr.finish_reason or "stop",
            }],
            "usage": nr.usage or {},
        }

    def default_models(self) -> list[str]:
        return ["gpt-4o", "gpt-4o-mini", "gpt-5"]


# ---------------- Anthropic adapter ----------------
class AnthropicAdapter(ProviderAdapter):
    name = "anthropic"

    def auth_header(self, secret: str) -> dict:
        return {"x-api-key": secret, "anthropic-version": "2023-06-01"}

    def parse_incoming(self, body: dict) -> NormalizedRequest:
        messages = list(body.get("messages", []))
        system = body.get("system")
        if system:
            messages = [{"role": "system", "content": system}] + messages
        return NormalizedRequest(
            model=body.get("model", ""),
            messages=messages,
            stream=bool(body.get("stream", False)),
            max_tokens=int(body.get("max_tokens") or 1024),
            temperature=float(body.get("temperature", 1.0)),
            extra={k: v for k, v in body.items()
                   if k not in ("model", "messages", "system", "stream", "max_tokens", "temperature")},
        )

    def serialize_request(self, nr: NormalizedRequest, secret: str) -> tuple[str, dict, dict]:
        headers = self.auth_header(secret)
        headers["Content-Type"] = "application/json"
        msgs = [m for m in nr.messages if m.get("role") != "system"]
        system = next((m["content"] for m in nr.messages if m.get("role") == "system"), None)
        body = {
            "model": nr.model,
            "messages": msgs,
            "max_tokens": nr.max_tokens,
            "stream": nr.stream,
            "temperature": nr.temperature,
            **nr.extra,
        }
        if system:
            body["system"] = system
        return "/v1/messages", headers, body

    def parse_response(self, raw: dict) -> NormalizedResponse:
        blocks = raw.get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        return NormalizedResponse(
            text=text,
            model=raw.get("model", ""),
            usage=raw.get("usage"),
            finish_reason=raw.get("stop_reason"),
            raw=raw,
        )

    def format_response(self, nr: NormalizedResponse) -> dict:
        return {
            "id": "msg_" + nr.model,
            "type": "message",
            "role": "assistant",
            "model": nr.model,
            "content": [{"type": "text", "text": nr.text}],
            "stop_reason": nr.finish_reason or "end_turn",
            "usage": nr.usage or {},
        }

    def default_models(self) -> list[str]:
        return ["claude-sonnet-4-0", "claude-opus-4-0"]


# ---------------- Google (Gemini) adapter ----------------
class GoogleAdapter(ProviderAdapter):
    """Google Generative Language API (Gemini) adapter.
    
    API format: https://ai.google.dev/gemini-api/docs/models/gemini
    Endpoint: /v1beta/models/{model}:generateContent
    Auth: x-goog-api-key header
    """
    name = "google"

    def auth_header(self, secret: str) -> dict:
        return {"x-goog-api-key": secret, "Content-Type": "application/json"}

    def parse_incoming(self, body: dict) -> NormalizedRequest:
        # Client sends OpenAI-compatible format; we convert to internal
        messages = list(body.get("messages", []))
        system = body.get("system")
        if system:
            messages = [{"role": "system", "content": system}] + messages
        return NormalizedRequest(
            model=body.get("model", ""),
            messages=messages,
            stream=bool(body.get("stream", False)),
            max_tokens=int(body.get("max_tokens") or 1024),
            temperature=float(body.get("temperature", 1.0)),
            extra={k: v for k, v in body.items()
                   if k not in ("model", "messages", "system", "stream", "max_tokens", "temperature")},
        )

    def serialize_request(self, nr: NormalizedRequest, secret: str) -> tuple[str, dict, dict]:
        headers = self.auth_header(secret)
        # Google format: contents array with parts
        contents = []
        for m in nr.messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if role == "system":
                # Google puts system in systemInstruction, not contents
                continue
            # Map roles: user/user, assistant/model
            gr = "model" if role == "assistant" else "user"
            contents.append({"role": gr, "parts": [{"text": content}]})
        
        # System instruction
        system_instruction = None
        for m in nr.messages:
            if m.get("role") == "system":
                system_instruction = {"parts": [{"text": m.get("content", "")}]}
                break
        
        body = {
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": nr.max_tokens,
                "temperature": nr.temperature,
            },
            **nr.extra,
        }
        if system_instruction:
            body["systemInstruction"] = system_instruction
            
        return "/v1beta/models/generateContent", headers, body

    def parse_response(self, raw: dict) -> NormalizedResponse:
        # Google response: candidates[0].content.parts[0].text
        text = ""
        try:
            candidates = raw.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts)
        except (KeyError, IndexError, TypeError):
            text = ""
        
        usage = raw.get("usageMetadata")
        if usage:
            usage = {
                "prompt_tokens": usage.get("promptTokenCount", 0),
                "completion_tokens": usage.get("candidatesTokenCount", 0),
                "total_tokens": usage.get("totalTokenCount", 0),
            }
        
        return NormalizedResponse(
            text=text,
            model=raw.get("modelVersion", ""),
            usage=usage,
            finish_reason=raw.get("candidates", [{}])[0].get("finishReason"),
            raw=raw,
        )

    def format_response(self, nr: NormalizedResponse) -> dict:
        # Return OpenAI-compatible format for client
        return {
            "id": "kv-" + nr.model,
            "object": "chat.completion",
            "model": nr.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": nr.text},
                "finish_reason": nr.finish_reason or "stop",
            }],
            "usage": nr.usage or {},
        }

    def default_models(self) -> list[str]:
        return ["gemini-1.5-pro", "gemini-1.5-flash", "gemini-2.0-flash-exp"]


# ---------------- Custom (OpenAI-compatible) adapter ----------------
class CustomAdapter(ProviderAdapter):
    """Custom OpenAI-compatible endpoint adapter.
    
    For user-hosted or third-party OpenAI-compatible APIs (SiliconFlow, Together, etc.).
    Uses same protocol as OpenAI but allows custom base URL via config.
    """
    name = "custom"

    def auth_header(self, secret: str) -> dict:
        return {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}

    def parse_incoming(self, body: dict) -> NormalizedRequest:
        # Same as OpenAI
        return NormalizedRequest(
            model=body.get("model", ""),
            messages=body.get("messages", []),
            stream=bool(body.get("stream", False)),
            max_tokens=int(body.get("max_tokens") or body.get("max_completion_tokens") or 1024),
            temperature=float(body.get("temperature", 1.0)),
            extra={k: v for k, v in body.items()
                   if k not in ("model", "messages", "stream", "max_tokens", "max_completion_tokens", "temperature")},
        )

    def serialize_request(self, nr: NormalizedRequest, secret: str) -> tuple[str, dict, dict]:
        headers = self.auth_header(secret)
        body = {
            "model": nr.model,
            "messages": nr.messages,
            "stream": nr.stream,
            "max_tokens": nr.max_tokens,
            "temperature": nr.temperature,
            **nr.extra,
        }
        return "/chat/completions", headers, _inject_stream_usage(body, nr)

    def parse_response(self, raw: dict) -> NormalizedResponse:
        # Same as OpenAI
        try:
            text = raw["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            text = ""
        return NormalizedResponse(
            text=text or "",
            model=raw.get("model", ""),
            usage=raw.get("usage"),
            finish_reason=(raw.get("choices") or [{}])[0].get("finish_reason"),
            raw=raw,
        )

    def format_response(self, nr: NormalizedResponse) -> dict:
        # Same as OpenAI
        return {
            "id": "kv-" + nr.model,
            "object": "chat.completion",
            "model": nr.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": nr.text},
                "finish_reason": nr.finish_reason or "stop",
            }],
            "usage": nr.usage or {},
        }

    def default_models(self) -> list[str]:
        return ["auto"]


# ---------------- 上游 base url 正規化 ----------------
# 邊啲 provider 嘅 upstream path 係相對 base 嘅 "/chat/completions"
# （見 OpenAIAdapter / CustomAdapter 嘅 serialize_request）→ base 必須以 "/v1"
# 結尾，先會打到真正嘅 API endpoint。
# anthropic 嘅 path 係 "/v1/messages"（/v1 已經喺 path 入面）→ base 唔可以有 /v1。
_V1_REQUIRED_PROVIDERS = ("openai", "custom")


def resolve_upstream_base(provider: str, endpoint_base_url: str = "") -> str:
    """統一決定 upstream base url（proxy path 同探活 path 共用同一個正規化）。

    背景（2026-10-29 實測）：用戶將 hcnsec credential 嘅 endpoint_base_url 存成
    "https://api.hcnsec.cn"（冇 /v1）→ OpenAI 兼容 adapter 砌出
    "https://api.hcnsec.cn/chat/completions" → 打到 gateway 嘅 SPA 頁面 →
    **HTTP 200 + HTML** → proxy 判「上游非 JSON」→ 502。

    極難 debug 嘅地方：endpoint discovery 會自己 strip 尾 /v1 再加 /v1/models，
    所以「偵測模型」正常、dashboard 全部綠，但 proxy 100% 壞 —— 兩邊睇落冇矛盾。

    規則：openai / custom 兼容 provider 一律保證 base 以 /v1 結尾。
    """
    base = (endpoint_base_url or "").strip().rstrip("/")
    if not base:
        base = (config.OPENAI_BASE_URL if provider in _V1_REQUIRED_PROVIDERS
                else config.ANTHROPIC_BASE_URL)
    if provider in _V1_REQUIRED_PROVIDERS and not base.endswith("/v1"):
        base += "/v1"
    return base


# ---------------- registry ----------------
ADAPTERS = {
    "openai": OpenAIAdapter(),
    "anthropic": AnthropicAdapter(),
    "google": GoogleAdapter(),
    "custom": CustomAdapter(),
}


def get_adapter(provider: str) -> ProviderAdapter:
    a = ADAPTERS.get(provider)
    if a is None:
        raise KeyError(f"unsupported provider: {provider}")
    return a

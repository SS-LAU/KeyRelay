"""Endpoint discovery for KeyRelay credentials.

Walk-up endpoint probe: given a base URL + secret + provider hint, decide
`endpoint_kind` (openai / anthropic / google / custom), pull the upstream's
advertised model list, and write friendly label / timestamp / models back.

設計重點：
- **永不 raise**：所有錯誤返 `{ok: False, error}`，絕不炸 calling route
- **唔洩漏 secret**：plaintext secret 只喺 in-memory 短暫使用；error message 唔包 secret
- **唔卡住 API**：discover_cred() 同步做但 timeout 2s；calling route 用 BackgroundTasks 排
- **trust_env=False**：避免 HTTP_PROXY 陷阱（KeyRelay 一貫做法）
"""
from __future__ import annotations

import time
from typing import Any

import httpx

import server.config as _cfg

# Provider signature patterns：
# - openai / custom：GET {base}/v1/models 返 {"data": [{"id": "..."}]}
# - anthropic：冇 /v1/models 公開 endpoint，靠 POST /v1/messages 探得到 4xx 確認 reachable
# - google：GET {base}/v1beta/models（path 唔同，唔靠呢個 discovery）
_DEFAULT_TIMEOUT = 2.0
_USER_AGENT = "KeyRelay/discovery"


def _normalize_base(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if not base:
        return ""
    # 容錯：用戶寫 https://integrate.api.nvidia.com/v1 或 https://integrate.api.nvidia.com 都接受
    # 我們 probe 嘅時候會明確 append /v1/models / /v1/messages
    return base


def _probe_openai(base: str, secret: str, timeout: float = _DEFAULT_TIMEOUT) -> dict[str, Any]:
    """嘗試 GET {base}/v1/models（OpenAI-compatible）。"""
    url = base + "/v1/models"
    headers = {"User-Agent": _USER_AGENT}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    t0 = time.monotonic()
    try:
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=False,
                         verify=_cfg.VERIFY_UPSTREAM_TLS) as cli:
            r = cli.get(url, headers=headers)
    except httpx.HTTPError as e:
        return {"ok": False, "kind": "openai", "error": f"connect failed: {type(e).__name__}", "latency_ms": None}
    latency_ms = round((time.monotonic() - t0) * 1000, 1)
    if r.status_code != 200:
        return {"ok": False, "kind": "openai", "error": f"/v1/models 返 {r.status_code}", "latency_ms": latency_ms}
    try:
        payload = r.json()
    except Exception:
        return {"ok": False, "kind": "openai", "error": "/v1/models 返非 JSON", "latency_ms": latency_ms}
    data = payload.get("data", []) if isinstance(payload, dict) else []
    models: list[str] = []
    for m in data:
        if isinstance(m, dict) and m.get("id"):
            models.append(m["id"])
    if not models:
        return {"ok": False, "kind": "openai", "error": "/v1/models 空清單", "latency_ms": latency_ms}
    return {
        "ok": True, "kind": "openai",
        "models": models, "latency_ms": latency_ms,
        "provider_label": _label_for_openai(base, models),
    }


def _probe_anthropic(base: str, secret: str, timeout: float = _DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Anthropic 冇 /v1/models —— POST /v1/messages 探：401/400/200 都算 reachable（取決於 secret）。
    唔能靠 200 拎 model list（要先有真·有效 request body）；返 ok=True + models=[] 即可。
    """
    url = base + "/v1/messages"
    headers = {"User-Agent": _USER_AGENT, "content-type": "application/json"}
    if secret:
        headers["x-api-key"] = secret
        headers["anthropic-version"] = "2023-06-01"
    body = {"model": "claude-3-5-haiku-20241022", "max_tokens": 1, "messages": [{"role": "user", "content": "x"}]}
    t0 = time.monotonic()
    try:
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=False,
                         verify=_cfg.VERIFY_UPSTREAM_TLS) as cli:
            r = cli.post(url, headers=headers, json=body)
    except httpx.HTTPError as e:
        return {"ok": False, "kind": "anthropic", "error": f"connect failed: {type(e).__name__}", "latency_ms": None}
    latency_ms = round((time.monotonic() - t0) * 1000, 1)
    # 200 = 通了；401/403 = reachable（auth fail）；400 = reachable（bad request payload）都算 ok
    if r.status_code < 500:
        return {"ok": True, "kind": "anthropic", "models": [], "latency_ms": latency_ms,
                "provider_label": _label_for_anthropic(base)}
    return {"ok": False, "kind": "anthropic", "error": f"/v1/messages 返 {r.status_code}", "latency_ms": latency_ms}


def _label_for_openai(base: str, models: list[str]) -> str:
    """從 base URL 估 label；命名前綴 + 「第一個熱門 model」提示。"""
    b = base.lower()
    if "nvidia" in b or "integrate.api.nvidia" in b:
        return "NVIDIA NIM"
    if "openai.com" in b:
        return "OpenAI"
    if "siliconflow" in b:
        return "SiliconFlow"
    if "groq" in b:
        return "Groq"
    if "together" in b:
        return "Together"
    if "azure" in b:
        return "Azure OpenAI"
    return f"OpenAI-compatible ({b.split('//',1)[-1].split('/',1)[0]})"


def _label_for_anthropic(base: str) -> str:
    b = base.lower()
    if "anthropic.com" in b:
        return "Anthropic"
    return f"Anthropic-compatible ({b.split('//',1)[-1].split('/',1)[0]})"


def discover_endpoint(base_url: str, secret: str, provider_hint: str = "") -> dict[str, Any]:
    """主入口：依 provider_hint 揀 probe，否則先試 openai 再試 anthropic。
    Returns: dict with keys ok(bool), kind, models, latency_ms, provider_label, error?
    """
    base = _normalize_base(base_url)
    if not base:
        return {"ok": False, "error": "endpoint_base_url 為空"}
    hint = (provider_hint or "").lower()
    if hint in ("anthropic", "claude"):
        return _probe_anthropic(base, secret)
    if hint in ("google", "gemini"):
        # google 嘅 discovery 唔做（佢用 path-relative endpoints，唔值得喺呢度實作）
        return {"ok": True, "kind": "google", "models": [], "provider_label": "Google"}
    # openai first, fallback anthropic
    r = _probe_openai(base, secret)
    if r.get("ok"):
        return r
    # fallback anthropic
    r2 = _probe_anthropic(base, secret)
    if r2.get("ok"):
        # anthropic probe 成功但 models 空 → 改用 _label_for_openai（基於 URL 估 label），
        # 因為 NVIDIA NIM / Groq 呢類都係 OpenAI-compatible 但有自家 /v1/messages 唔通。
        r2["provider_label"] = _label_for_openai(base, [])
        r2["kind"] = "openai"  # 仍標 openai，因為 openai-compatible
        return r2
    return r  # 都唔通就返 openai 嘅 error（hint 比較貼近）

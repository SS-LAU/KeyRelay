"""B6 Config Generator — 客戶端設定產生器。

安全契約（對應規格 B6 / 開發守則 #5 / crypto.gen_proxy_token 註解）：
  - 服務端只存 token 嘅 SHA-256 hash，**冇 plaintext**；所以 config 入面嘅 token
    只可以喺 reveal-once 路徑（setup / rotate 回應）出現，由前端喺記憶體入面
    組裝、copy 後即清 DOM。
  - build_client_config()（預設）只產生 **masked** 設定（token 位係 placeholder），
    永遠唔會嵌入真實 token → 後端 API 永遠唔會喺 response 漏 token。
  - build_client_config_with_token() 係前端 reveal 用，token 只經參數傳入、唔落碟、唔落 log。
"""
import re

TOKEN_PLACEHOLDER = "<YOUR_PROXY_TOKEN>"

# 常見 plaintext token 形態：64 位 hex / sk-... / sk-ant-...
_TOKEN_SHAPE_RE = re.compile(r"\b[0-9a-f]{64}\b|sk-[A-Za-z0-9_\-]{20,}|sk-ant-[A-Za-z0-9_\-]{20,}")


def proxy_base_url(host: str = "127.0.0.1", port: int = 18317) -> str:
    """OpenAI-compatible 客戶端用嘅 base_url（**含** /v1）。"""
    return f"http://{host}:{port}/v1"


def proxy_root_url(host: str = "127.0.0.1", port: int = 18317) -> str:
    """Claude Code / Anthropic SDK 用嘅 base_url（**唔可以**含 /v1）。

    實戰（2026-09-07，Milestone B Exit Gate）：Anthropic SDK 會自己 append
    `/v1/messages`，所以 `ANTHROPIC_BASE_URL` 只能畀 root。畀足 `.../v1` 會變
    `POST /v1/v1/messages` → **405 Method Not Allowed**，Claude Code 直接開唔到。
    """
    return f"http://{host}:{port}"


def _normalize_base_url(base_url: str, provider: str) -> str:
    """claude-code：剝走多餘嘅 /v1 尾綴（用家可能直接抄 openai 嗰條 URL）。"""
    if provider == "claude-code":
        b = (base_url or "").rstrip("/")
        if b.endswith("/v1"):
            return b[:-3]
        return b or proxy_root_url()
    return base_url or proxy_base_url()


def _validate_provider(provider: str) -> str:
    if provider in ("openai-compatible", "claude-code"):
        return provider
    raise ValueError(f"unsupported provider: {provider}")


def build_client_config(base_url: str | None = None, provider: str = "openai-compatible") -> str:
    """預設設定：token 位用 placeholder，唔會嵌入真實 token。

    供 `GET /api/proxy-config` 使用，後端層保證唔漏 plaintext。
    """
    _validate_provider(provider)
    base_url = _normalize_base_url(base_url, provider)
    if provider == "openai-compatible":
        return (
            "# KeyRelay 鑰驛 — OpenAI-compatible client 設定\n"
            "# base_url 指向本地 proxy；api_key = 你嘅 Proxy Token（撳「複製設定」reveal 一次後貼入）\n"
            f"OPENAI_BASE_URL={base_url}\n"
            f"OPENAI_API_KEY={TOKEN_PLACEHOLDER}\n"
        )
    # claude-code
    return (
        "# KeyRelay 鑰驛 — Claude Code / Anthropic client 設定\n"
        "# base_url 指向本地 proxy；api_key = 你嘅 Proxy Token（撳「複製設定」reveal 一次後貼入）\n"
        f"ANTHROPIC_BASE_URL={base_url}\n"
        f"ANTHROPIC_API_KEY={TOKEN_PLACEHOLDER}\n"
    )


def build_client_config_with_token(base_url: str, token: str, provider: str = "openai-compatible") -> str:
    """reveal-once 路徑：前端喺 rotate/setup 之後，用瞬態 plaintext token 組裝。

    token 只經參數傳入，唔落碟、唔落 log；前端 copy 後即清 DOM。
    """
    _validate_provider(provider)
    base_url = _normalize_base_url(base_url, provider)
    if provider == "openai-compatible":
        return (
            f"OPENAI_BASE_URL={base_url}\n"
            f"OPENAI_API_KEY={token}\n"
        )
    return (
        f"ANTHROPIC_BASE_URL={base_url}\n"
        f"ANTHROPIC_API_KEY={token}\n"
    )


def mask_token(config_text: str, token: str) -> str:
    """將 config 入面嘅真實 token 替換成 placeholder（前端 copy 後清 DOM 前最後一重保險）。"""
    if not token:
        return config_text
    return config_text.replace(token, TOKEN_PLACEHOLDER)


def has_token_shape(text: str) -> bool:
    """偵測文本入面有冇類似 plaintext token 嘅形態。"""
    return bool(_TOKEN_SHAPE_RE.search(text))

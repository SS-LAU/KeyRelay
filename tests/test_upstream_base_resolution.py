"""upstream base url 正規化嘅回歸測試。

背景（2026-10-29 實測）
    用戶將 hcnsec 嘅 credential endpoint_base_url 存成 "https://api.hcnsec.cn"
    （冇 /v1）。KeyRelay 嘅 OpenAI 兼容 adapter path 係 "/chat/completions"（相對 base），
    於是實際打到 "https://api.hcnsec.cn/chat/completions" → gateway 回 **HTTP 200 +
    HTML SPA 頁面** → proxy 判「上游非 JSON」→ 502。

    極難 debug 嘅地方：endpoint discovery 自己 strip/加 /v1，所以「偵測模型」正常、
    dashboard 全部綠，但 proxy 100% 壞 —— 兩邊睇落冇矛盾。

    修正：provider.resolve_upstream_base() 統一正規化，proxy path 同探活 path 共用。
"""
import httpx
import pytest

import server.config as config
import server.proxy.engine as engine
import server.proxy.provider as P


class _FakeKey:
    def __init__(self, provider="openai", endpoint_base_url=""):
        self.provider = provider
        self.endpoint_base_url = endpoint_base_url


def test_openai_base_gets_v1_appended():
    """openai 兼容 adapter 嘅 path 係 /chat/completions → base 必須以 /v1 結尾。"""
    assert P.resolve_upstream_base("openai", "https://api.hcnsec.cn") == \
        "https://api.hcnsec.cn/v1"


def test_openai_base_already_has_v1_unchanged():
    assert P.resolve_upstream_base("openai", "https://api.hcnsec.cn/v1") == \
        "https://api.hcnsec.cn/v1"


def test_trailing_slash_and_whitespace_normalised():
    assert P.resolve_upstream_base("openai", "  https://api.hcnsec.cn/  ") == \
        "https://api.hcnsec.cn/v1"


def test_custom_provider_also_requires_v1():
    """custom adapter 嘅 path 同樣係 /chat/completions。"""
    assert P.resolve_upstream_base("custom", "https://gw.example.com") == \
        "https://gw.example.com/v1"


def test_anthropic_base_must_not_get_v1():
    """anthropic 嘅 path 係 /v1/messages（/v1 已在 path 入面）→ base 唔可以加 /v1。"""
    assert P.resolve_upstream_base("anthropic", "https://api.anthropic.com") == \
        "https://api.anthropic.com"
    assert P.resolve_upstream_base("anthropic", config.ANTHROPIC_BASE_URL) == \
        config.ANTHROPIC_BASE_URL


def test_empty_endpoint_falls_back_to_provider_default():
    assert P.resolve_upstream_base("openai", "") == config.OPENAI_BASE_URL


def test_final_url_lands_on_v1_chat_completions():
    """最關鍵：resolve 出嚟嘅 base + adapter path = 真正嘅 API endpoint。"""
    base = P.resolve_upstream_base("openai", "https://api.hcnsec.cn")
    path, _h, _b = P.get_adapter("openai").serialize_request(
        P.NormalizedRequest(model="m", messages=[{"role": "user", "content": "hi"}]),
        "sk-test",
    )
    assert base + path == "https://api.hcnsec.cn/v1/chat/completions"


def test_make_client_uses_normalised_base():
    """make_client 一定要用正規化後嘅 base（唔係 raw endpoint_base_url）。"""
    c = engine.make_client("openai", "https://api.hcnsec.cn")
    try:
        assert str(c.base_url).rstrip("/") == "https://api.hcnsec.cn/v1"
    finally:
        import asyncio
        asyncio.run(c.aclose())


def test_resolve_is_idempotent():
    once = P.resolve_upstream_base("openai", "https://api.hcnsec.cn")
    assert P.resolve_upstream_base("openai", once) == once


# ---------------- discovery 嗰邊嘅相反慣例 ----------------
def test_discovery_normalize_strips_trailing_v1():
    """Discovery 會自己 append /v1/models → base 必須先剝走尾 /v1。"""
    from server.proxy.discovery import _normalize_base
    assert _normalize_base("https://api.hcnsec.cn/v1") == "https://api.hcnsec.cn"
    assert _normalize_base("https://api.hcnsec.cn") == "https://api.hcnsec.cn"
    assert _normalize_base("https://api.hcnsec.cn/v1/") == "https://api.hcnsec.cn"


def test_discovery_never_builds_double_v1():
    """base 帶 /v1 唔可以砌出 /v1/v1/models（2026-10-29 實測會 404）。"""
    from server.proxy.discovery import _normalize_base, _probe_openai
    base = _normalize_base("https://api.hcnsec.cn/v1")
    assert base + "/v1/models" == "https://api.hcnsec.cn/v1/models"


def test_discovery_probe_url_is_single_v1():
    """base 帶 /v1 唔可以砌出 /v1/v1/models（2026-10-29 實測會 404 → discovery 清空模型清單）。"""
    from server.proxy.discovery import _normalize_base
    url = _normalize_base("https://api.hcnsec.cn/v1") + "/v1/models"
    assert url == "https://api.hcnsec.cn/v1/models"
    assert "/v1/v1/" not in url

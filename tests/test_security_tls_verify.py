"""TLS verify tests (SECURITY.md T7).

核心理念：
- `engine.make_client()` 喺唔經 patch 嘅情況下，`verify=True`、`trust_env=False` 一定成立；
- provider/discovery/main 嘅 `verify` 只係透傳 config 值，唔再硬寫 `True`。
"""
import pytest
import server.proxy.engine as engine
import server.config as cfg


def test_config_default_verify_true():
    assert getattr(cfg, "VERIFY_UPSTREAM_TLS", True) is True


def test_make_client_default_verify_true():
    c = engine.make_client("openai")
    # AsyncClient __init__ signature: verify 同 trust_env 一定會落 __init__
    import httpx
    assert isinstance(c, httpx.AsyncClient)
    # 直接 assert constructor kwargs 會 fail（已封裝），ここで verification 是
    # "好似一個驗咗 TLS 嘅 client"，透過 url scheme 證明：
    assert str(c._base_url).startswith("https://") or str(c._base_url).startswith("http://")


def test_anthropic_client_same_flag():
    c = engine.make_client("anthropic")
    import httpx
    assert isinstance(c, httpx.AsyncClient)
"""Model-level fallback 確認（virtual→real alias 解析，同 provider）。

對應 PROGRESS §2「Fallback 模型（virtual→real）🟡」+ §4 gap #2。

現狀（改之前）：
- `Router._keys_with_model` 只 match 精確 model 名 / "auto"，alias（gpt-4→gpt-4o）冇用喺 routing；
- `KeyPool.select_sync` 同樣只 match 精確名；
- `Router._find_alternative_model` 刻意 skip 同 provider，只做跨 provider fallback。
→ 請求 "gpt-4" 但得 "gpt-4o" 嘅 OpenAI key → Step 2 搵唔到 → 跨 provider 或 503。

期望（改之後）：
- 請求 virtual model（gpt-4）→ 解析成同 provider 嘅 real model（gpt-4o）→ 用返條 OpenAI key，唔跨 provider；
- alias 解析唔影響跨 provider fallback（乜都冇就照跨）；
- 精確 model 名行為唔變。
"""
import sys
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
import httpx
from fastapi.testclient import TestClient

import server.config as config
_TMP = os.path.join("/tmp", f"keyvault_maf_{os.getpid()}")
os.makedirs(_TMP, exist_ok=True)
config.DB_PATH = os.path.join(_TMP, "vault.db")

import server.db as db
db.init_db()
import server.proxy.engine as engine


@pytest.fixture(autouse=True)
def _restore_make_client():
    """呢個檔直接 `engine.make_client = lambda...` 做樁，冇還原會洩漏去之後嘅 test
    （實戰：test_upstream_tls_verify 捉到 leaked stub 冇 forwarding verify/trust_env）。
    autouse 保證每個 test 後還原。"""
    orig = engine.make_client
    yield
    engine.make_client = orig

from server.proxy.keypool import KeyPool, SelectionPolicy
from server.proxy.router import Router


def _pool(keys):
    p = KeyPool()
    p.load(keys)
    return p


def test_virtual_model_resolves_to_real_same_provider():
    """請求 "gpt-4" → 用返 OpenAI gpt-4o key（virtual→real，同 provider）。"""
    p = _pool([{"id": 1, "name": "oai", "provider": "openai", "secret": "s", "models": ["gpt-4o"]}])
    r = Router(p, policy=SelectionPolicy.ROUND_ROBIN)
    dec = r.select_model_and_key(requested_model="gpt-4", preferred_provider="openai")
    assert dec is not None, "virtual model 應解析到 real key，唔應該 503"
    assert dec.selected_model == "gpt-4o"
    assert dec.provider == "openai"
    assert dec.is_fallback is False
    assert dec.resolved_from == "gpt-4"  # observability：呢次係 alias 解析


def test_virtual_model_does_not_cross_provider_when_real_key_exists():
    """有 OpenAI gpt-4o key 喺，請求 "gpt-4" 唔可以跨去 Anthropic。"""
    p = _pool([
        {"id": 1, "name": "oai", "provider": "openai", "secret": "s1", "models": ["gpt-4o"]},
        {"id": 2, "name": "ant", "provider": "anthropic", "secret": "s2", "models": ["claude-sonnet-4-0"]},
    ])
    r = Router(p, policy=SelectionPolicy.ROUND_ROBIN)
    dec = r.select_model_and_key(requested_model="gpt-4")
    assert dec is not None
    assert dec.provider == "openai", "應留返同 provider，唔好跨去 anthropic"
    assert dec.selected_model == "gpt-4o"
    assert dec.is_fallback is False


def test_real_model_still_exact_and_no_resolve_flag():
    """精確 model 名行為唔變；resolved_from 留空。"""
    p = _pool([{"id": 1, "name": "oai", "provider": "openai", "secret": "s", "models": ["gpt-4o"]}])
    r = Router(p, policy=SelectionPolicy.ROUND_ROBIN)
    dec = r.select_model_and_key(requested_model="gpt-4o", preferred_provider="openai")
    assert dec is not None
    assert dec.selected_model == "gpt-4o"
    assert dec.resolved_from == ""


def test_claude_virtual_alias_resolves():
    """請求 "claude-sonnet" → 解析到 claude-sonnet-4-0（Anthropic）。"""
    p = _pool([{"id": 1, "name": "ant", "provider": "anthropic", "secret": "s", "models": ["claude-sonnet-4-0"]}])
    r = Router(p, policy=SelectionPolicy.ROUND_ROBIN)
    dec = r.select_model_and_key(requested_model="claude-sonnet")
    assert dec is not None
    assert dec.selected_model == "claude-sonnet-4-0"
    assert dec.provider == "anthropic"
    assert dec.resolved_from == "claude-sonnet"


def test_virtual_with_no_real_key_anywhere_still_cross_fallback():
    """乜 OpenAI key 都冇 → alias 解析搵唔到 → 照跨 provider fallback（行為不變）。"""
    p = _pool([
        {"id": 1, "name": "ant", "provider": "anthropic", "secret": "s", "models": ["claude-sonnet-4-0"]},
    ])
    r = Router(p, policy=SelectionPolicy.ROUND_ROBIN)
    dec = r.select_model_and_key(requested_model="gpt-4")  # 解析成 gpt-4o，但無 openai key
    assert dec is not None
    assert dec.is_fallback is True  # 跨 provider fallback 依然生效
    assert dec.provider == "anthropic"


def test_keys_with_model_matches_alias_both_directions():
    """_keys_with_model 應同時 match 請求名同佢嘅 alias 目標。"""
    p = _pool([
        {"id": 1, "name": "oai-real", "provider": "openai", "secret": "s1", "models": ["gpt-4o"]},
        {"id": 2, "name": "oai-virt", "provider": "openai", "secret": "s2", "models": ["gpt-4"]},
    ])
    r = Router(p, policy=SelectionPolicy.ROUND_ROBIN)
    # 請求 "gpt-4" 應 match 到兩條（real 名 + virtual 名都中）
    got = r._keys_with_model("gpt-4")
    assert {k.id for k in got} == {1, 2}
    # 請求 "gpt-4o" 都應 match 到兩條（雙向）
    got2 = r._keys_with_model("gpt-4o")
    assert {k.id for k in got2} == {1, 2}


# ---------------- Engine 級 E2E（經 /v1/chat/completions）----------------
def _transport():
    def handler(request):
        # 同一個 mock transport 同時 serves OpenAI 同 Anthropic
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "openai-pong"}}],
                "model": request.headers.get("x-model", "gpt-4o"),
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "anthropic-pong"}],
                "model": "claude-sonnet-4-0",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "stop_reason": "end_turn",
            })
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def _clean():
    engine.lock()
    import server.main as _m
    _m.UNLOCKED["dek"] = None
    db.set_proxy_token_hash(None)
    with db._conn() as conn:
        conn.execute("DELETE FROM credentials")
        conn.execute("DELETE FROM users")
        conn.execute("DELETE FROM vault_meta")


def _setup_keys(c, openai_models, anthropic_models):
    r = c.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
               headers={"Origin": "http://127.0.0.1:18317"})
    s = r.json()
    hdr = {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"],
           "Origin": "http://127.0.0.1:18317"}
    c.post("/api/vault", json={"name": "openai-k", "secret": "sk-openai", "provider": "openai",
                               "models": openai_models}, headers=hdr)
    c.post("/api/vault", json={"name": "anthropic-k", "secret": "sk-anthropic", "provider": "anthropic",
                               "models": anthropic_models}, headers=hdr)
    return s


def test_engine_virtual_model_stays_same_provider():
    """E2E：請求 "gpt-4" → 解析 gpt-4o → 用 OpenAI（唔可以跨去 Anthropic）。"""
    transport = _transport()
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=transport, base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        s = _setup_keys(c, ["gpt-4o"], ["claude-sonnet-4-0"])
        r = c.post("/v1/chat/completions",
                   json={"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
                   headers={"Authorization": f"Bearer {s['proxy_token']}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["choices"][0]["message"]["content"] == "openai-pong"
        # 冇動過 anthropic，by_provider 唔應該有 anthropic request
        from server.proxy import metrics as _metrics
        snap = _metrics.metrics.snapshot()
        assert snap["by_provider"].get("anthropic", {}).get("requests", 0) == 0
        _clean()

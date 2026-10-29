"""Wildcard key（models=['auto']）嘅 model=auto 路由（2026-10-21 修）。

背景（實戰 bug）：
  hcnsec 兩條 key（`hc` / `HC-CC-24`）嘅 models 都係 ["auto"]，即「呢條 key 服務任何
  model，由上游（new-api）自己派」。舊 `Router._pick_default_model()` 喺統計階段
  `if m == "auto": continue` —— wildcard key 直接被排除 → model_key_count 空 →
  硬 fallback "gpt-4o-mini" → 上游根本無此 model → 503
  「No available channel for model gpt-4o-mini under group auto (distributor)」。
  2026-09-07 嗰 52 次 503 就係咁嚟。

修法：淨係得 wildcard key 時，返 "auto" 交畀上游自己派（hcnsec 實測支援 model=auto）。

本檔驗證：
  1. 淨 wildcard key → _pick_default_model 返 "auto"（唔係 gpt-4o-mini）
  2. 有 concrete model 嘅 key 仍然優先（唔會被 wildcard 蓋過）
  3. concrete + wildcard 混合 → 仍然揀 concrete（數量/成本排序不變）
  4. 真正 E2E：經 /v1/chat/completions 請求 model=auto → upstream 收到 "auto"、200
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
from fastapi.testclient import TestClient

import server.config as config

# ⚠️ 呢個檔**唔可以**喺 import 階段改 `config.DB_PATH` 去自己個 /tmp DB。
# config 係全 suite 共享嘅模組，import 階段改佢會永久污染其他所有 test，
# 令 conftest 嘅「絕對唔准寫入真實 vault.db」安全閘對成個 suite 失效
# （2026-10-29 實測：全 suite 442 errors，全部係安全閘開火）。
# 隔離唔使自己搞：conftest 嘅 autouse `clean_state()` 每個 test 前後都會
# 洗乾淨 credentials/users/vault_meta/events → 每個 test 本身已經係乾淨 DB。

import server.db as db
import server.proxy.engine as engine
from server.proxy.keypool import KeyPool, SelectionPolicy
from server.proxy.router import Router

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


@pytest.fixture(autouse=True)
def _restore_make_client():
    """本檔直接 `engine.make_client = lambda...` 做樁，必須還原，否則洩漏去之後嘅 test。"""
    orig = engine.make_client
    yield
    engine.make_client = orig


def _pool(keys):
    p = KeyPool()
    p.load(keys)
    return p


def _router(keys, policy=SelectionPolicy.ROUND_ROBIN):
    return Router(_pool(keys), policy=policy)


# ---------------- 單元層：_pick_default_model ----------------
def test_only_wildcard_keys_pick_auto():
    """淨係得 wildcard key（models=['auto']）→ 必須返 'auto'。

    舊實作返 "gpt-4o-mini"（上游無此 model → 503）。呢個就係 hcnsec 兩條 key 嘅情況。
    """
    r = _router([
        {"id": 6, "name": "hc", "provider": "anthropic", "secret": "s", "models": ["auto"]},
        {"id": 7, "name": "HC-CC-24", "provider": "anthropic", "secret": "s2", "models": ["auto"]},
    ])
    got = r._pick_default_model("chat", preferred_provider="anthropic")
    assert got == "auto", f"wildcard-only 應返 'auto'，實得 {got!r}（舊 bug 會返 gpt-4o-mini）"


def test_only_wildcard_keys_pick_auto_without_provider_filter():
    """唔指定 preferred_provider 都一樣返 'auto'。"""
    r = _router([
        {"id": 6, "name": "hc", "provider": "anthropic", "secret": "s", "models": ["auto"]},
    ])
    assert r._pick_default_model("chat") == "auto"


def test_concrete_model_still_wins_over_wildcard():
    """有 concrete model 嘅 key 仍然優先（wildcard 唔會蓋過具體 model）。"""
    r = _router([
        {"id": 1, "name": "oai", "provider": "openai", "secret": "s1", "models": ["gpt-4o"]},
        {"id": 6, "name": "hc", "provider": "anthropic", "secret": "s2", "models": ["auto"]},
    ])
    # openai 有 gpt-4o、anthropic 只有 wildcard → 統計應該有 gpt-4o
    got = r._pick_default_model("chat")
    assert got == "gpt-4o", f"應揀 concrete model gpt-4o，實得 {got!r}"


def test_mixed_concrete_and_wildcard_same_provider_prefers_concrete():
    """同一 provider 內 concrete + wildcard 混合 → 仍然揀 concrete（排序規則不變）。"""
    r = _router([
        {"id": 1, "name": "k1", "provider": "anthropic", "secret": "s1",
         "models": ["claude-3-5-haiku"]},
        {"id": 2, "name": "k2", "provider": "anthropic", "secret": "s2", "models": ["auto"]},
    ])
    got = r._pick_default_model("chat", preferred_provider="anthropic")
    assert got == "claude-3-5-haiku", f"應揀 concrete，實得 {got!r}"


def test_no_healthy_key_still_falls_back_to_gpt4o_mini():
    """完全冇 healthy key → 維持舊 fallback gpt-4o-mini（行為不變）。"""
    r = _router([])
    assert r._pick_default_model("chat") == "gpt-4o-mini"


def test_select_model_and_key_with_auto_returns_auto_and_wildcard_key():
    """Router 層 E2E：requested_model='auto' → selected_model='auto'，並揀中 wildcard key。"""
    r = _router([
        {"id": 6, "name": "hc", "provider": "anthropic", "secret": "s", "models": ["auto"]},
    ])
    dec = r.select_model_and_key(requested_model="auto", task_type="chat",
                                 preferred_provider="anthropic")
    assert dec is not None, "wildcard key 應該匹配到，唔應該 503"
    assert dec.selected_model == "auto", f"實得 {dec.selected_model!r}"
    assert dec.selected_key.id == 6
    assert dec.provider == "anthropic"


# ---------------- Engine 級 E2E ----------------
def _capture_transport(captured: list):
    """MockTransport：記低 upstream 收到嘅 model，回一個合法 Anthropic shape。

    用 /v1/messages（anthropic provider）—— hcnsec 兩條 key 嘅 provider 就係 anthropic。
    """
    def handler(request):
        body = request.content.decode("utf-8", "replace")
        try:
            import json as _json
            model = _json.loads(body).get("model")
        except Exception:
            model = None
        captured.append({"path": request.url.path, "model": model})
        return httpx.Response(200, json={
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": model or "unknown",
            "content": [{"type": "text", "text": "pong"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "stop_reason": "end_turn",
        })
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


def test_engine_auto_model_reaches_upstream_as_auto():
    """E2E：model=auto 經 /v1/messages → upstream 真係收到 "auto"（唔係 gpt-4o-mini）。"""
    captured: list = []
    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=_capture_transport(captured), base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        r = c.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                   headers=ORIGIN)
        s = r.json()
        hdr = {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], **ORIGIN}
        c.post("/api/vault", json={"name": "hc", "secret": "sk-hc", "provider": "anthropic",
                                   "models": ["auto"]}, headers=hdr)
        resp = c.post("/v1/messages",
                      json={"model": "auto", "max_tokens": 64,
                            "messages": [{"role": "user", "content": "hi"}]},
                      headers={"Authorization": f"Bearer {s['proxy_token']}"})
        assert resp.status_code == 200, resp.text
        assert captured, "upstream 應該收到 request"
        assert captured[0]["model"] == "auto", (
            f"upstream 收到嘅 model 係 {captured[0]['model']!r}，應該係 'auto'"
            f"（舊 bug 會收到 'gpt-4o-mini' → 上游 503）")
        _clean()


def test_engine_auto_model_no_longer_503_gpt4o_mini():
    """Regression：唔准再出現 503「No available channel for model gpt-4o-mini」。"""
    captured: list = []

    def handler(request):
        body = request.content.decode("utf-8", "replace")
        try:
            import json as _json
            model = _json.loads(body).get("model")
        except Exception:
            model = None
        captured.append(model)
        if model == "gpt-4o-mini":
            # 模擬上游對唔存在 model 嘅拒絕（new-api 嘅真實錯誤）
            return httpx.Response(503, json={
                "error": {"code": "model_not_found",
                          "message": f"No available channel for model {model} under group auto"},
            })
        return httpx.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant",
            "model": model or "unknown",
            "content": [{"type": "text", "text": "pong"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "stop_reason": "end_turn",
        })

    engine.make_client = lambda provider, *a, **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://mock")
    with TestClient(__import__("server.main", fromlist=["app"]).app,
                    base_url="http://127.0.0.1:18317") as c:
        _clean()
        r = c.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                   headers=ORIGIN)
        s = r.json()
        hdr = {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], **ORIGIN}
        c.post("/api/vault", json={"name": "hc", "secret": "sk-hc", "provider": "anthropic",
                                   "models": ["auto"]}, headers=hdr)
        resp = c.post("/v1/messages",
                      json={"model": "auto", "max_tokens": 64,
                            "messages": [{"role": "user", "content": "hi"}]},
                      headers={"Authorization": f"Bearer {s['proxy_token']}"})
        assert resp.status_code == 200, resp.text
        assert "gpt-4o-mini" not in captured, f"唔應該送 gpt-4o-mini 上游：{captured}"
        _clean()

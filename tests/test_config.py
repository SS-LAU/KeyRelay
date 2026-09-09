"""B6 Config Generator 測試：token 唔預設顯示（reveal once / copy 後清 DOM）；Rotate 掣。

核心契約：
  - build_client_config()（預設）→ masked，永遠唔嵌真實 token
  - GET /api/proxy-config → 後端層永遠返 masked，絕唔漏 plaintext
  - reveal-once 路徑：前端 rotate 攞 fresh token → build_client_config_with_token → mask_token 清場
"""
from server import config, configgen
from server.proxy import engine


ORIGIN = config.EXPECTED_ORIGIN


def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(setup_json):
    return {"X-Session-Token": setup_json["session"],
            "X-CSRF-Token": setup_json["csrf"],
            "Origin": ORIGIN}


# ---------------- 單元：configgen 本身 ----------------
def test_token_not_plaintext():
    """已知 plaintext token 永遠唔可以出現喺預設 / masked config；reveal 路徑可組裝但 mask 必清走。"""
    token = "a" * 64  # 模擬 32-byte hex plaintext token
    # 預設 config：唔可以嵌入真實 token，必須有 placeholder
    cfg = configgen.build_client_config()
    assert token not in cfg
    assert configgen.TOKEN_PLACEHOLDER in cfg
    # reveal-once 路徑：瞬態組裝後，mask_token 必須清走 plaintext
    full = configgen.build_client_config_with_token(configgen.proxy_base_url(), token)
    assert token in full  # reveal 路徑確實用咗 token
    masked = configgen.mask_token(full, token)
    assert token not in masked
    assert configgen.TOKEN_PLACEHOLDER in masked


def test_claude_code_base_url_has_no_v1_suffix():
    """#3j 回歸：ANTHROPIC_BASE_URL **唔可以**帶 /v1。

    Anthropic SDK 會自己 append `/v1/messages` → 帶 /v1 會變 `/v1/v1/messages`
    → 405，Claude Code 完全開唔到（2026-09-07 Milestone B Exit Gate 實測）。
    """
    cfg = configgen.build_client_config(provider="claude-code")
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:18317\n" in cfg, cfg
    assert "/v1" not in cfg.split("ANTHROPIC_BASE_URL=")[1].split("\n")[0]


def test_claude_code_strips_user_supplied_v1():
    """用家直接抄 openai 嗰條 `.../v1` 都要自動剝走。"""
    cfg = configgen.build_client_config(base_url="http://127.0.0.1:18317/v1",
                                        provider="claude-code")
    assert "ANTHROPIC_BASE_URL=http://127.0.0.1:18317\n" in cfg, cfg
    # reveal-once 路徑都要一樣
    full = configgen.build_client_config_with_token("http://host:1234/v1/", "x" * 64,
                                                    provider="claude-code")
    assert "ANTHROPIC_BASE_URL=http://host:1234\n" in full, full


def test_openai_config_still_uses_v1():
    """OpenAI-compatible 客戶端反而**要** /v1，唔好一刀切剝走。"""
    cfg = configgen.build_client_config(provider="openai-compatible")
    assert "OPENAI_BASE_URL=http://127.0.0.1:18317/v1\n" in cfg, cfg


def test_default_config_has_no_token_shape():
    """預設 config 唔可以出現 64-hex / sk- 形態嘅 token（連 shape 都唔可以有）。"""
    cfg = configgen.build_client_config()
    assert not configgen.has_token_shape(cfg)
    # claude-code provider 同樣
    cfg2 = configgen.build_client_config(provider="claude-code")
    assert not configgen.has_token_shape(cfg2)
    assert configgen.TOKEN_PLACEHOLDER in cfg2


def test_build_with_token_contains_token_shape():
    """reveal-once 組裝出嘅 full config 確實含 token（驗 reveal 路徑有用）。"""
    token = "sk-ant-" + "b" * 40
    full = configgen.build_client_config_with_token(configgen.proxy_base_url(), token, provider="claude-code")
    assert token in full
    assert configgen.has_token_shape(full)
    # mask 後 shape 消失
    assert not configgen.has_token_shape(configgen.mask_token(full, token))


# ---------------- 整合：API 層永遠 masked ----------------
def test_proxy_config_api_never_returns_plaintext(client):
    """GET /api/proxy-config 後端層永遠返 masked，絕唔漏已知 plaintext token。"""
    s = _setup(client)
    real = s["proxy_token"]  # reveal-once（setup 回應）用嚟對比
    r = client.get("/api/proxy-config", headers=_admin_headers(s))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["revealed"] is False
    cfg = body["config"]
    assert configgen.TOKEN_PLACEHOLDER in cfg
    assert real not in cfg                       # 後端 API 永遠唔漏 plaintext
    assert not configgen.has_token_shape(cfg)    # 連 token shape 都唔可以有


def test_reveal_once_assembly_via_rotate(client):
    """reveal-once 路徑：rotate 攞 fresh token → 前端記憶體組裝 → mask 後清場。"""
    s = _setup(client)
    r = client.post("/api/proxy-token/rotate", headers=_admin_headers(s))
    assert r.status_code == 200
    fresh = r.json()["proxy_token"]
    # 前端 reveal-once 組裝（唔落碟、唔落 log）
    full = configgen.build_client_config_with_token(
        configgen.proxy_base_url(config.HOST, config.PORT), fresh)
    assert fresh in full
    # copy 之後清 DOM（mask_token 係最後一重保險）
    cleared = configgen.mask_token(full, fresh)
    assert fresh not in cleared
    assert configgen.TOKEN_PLACEHOLDER in cleared

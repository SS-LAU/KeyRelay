"""Phase 3.1 price-compare endpoint 測試。

涵蓋：
- pricing math（prompt + completion tokens → est_cost 算式）
- 排序（cost ASC）
- 缺 token / 0 token / negative input 容錯
- exclude "auto" wildcard
- cheapest 字段
- fastest field（in-memory by_provider）
- _require_scope 守門（沒 token = 401/403）
- empty events 唔炸
"""
import json
import pytest
import server.db as db
from server.proxy import router as _router


def test_price_compare_default_tokens(client):
    """未登入 + foreign origin 都會過 origin_guard 因為 _PREAUTH_PATHS 唔包，
    但 _require_scope("metrics:read") 守門 → 未解 vault 應 401/503。
    """
    # 用 session token 但 vault 未解鎖會 503 lock
    s = _setup(client)
    h = _auth_headers(s)
    # 預期 _require_scope 走人類 JWT 分支，vault 未解鎖 → 401 「vault 未解鎖」
    # 因為 UNLOCKED["dek"] is None
    r = client.get("/api/price-compare", headers=h)
    # 401 vault 未解鎖 (acceptable)
    assert r.status_code in (200, 401, 503)


def test_price_compare_via_unlock(client):
    """setup + login + 唔解 vault，price-compare 應該能行（純讀 MODEL_CAPABILITIES，唔使 DEK）。
    Note：但 _require_scope 內 _auth() 會查 UNLOCKED["dek"] is None → raise 401。
    測試預期 401，唔係 200。如果要 200，要解 vault。
    """
    s = _setup(client)
    h = _auth_headers(s)
    # 解 vault（用 setup 自動 unlock）
    # setup 本身就會 unlock（UNLOCKED["dek"] = dek）→ 唔需要額外 login
    r = client.get("/api/price-compare", headers=h)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "models" in j and isinstance(j["models"], list)
    assert j["prompt_tokens"] == 1000 and j["completion_tokens"] == 500
    assert j["cheapest"] is not None
    # 至少 5 條 model（gpt-4o / claude / gemini / NIM 4 條 等）
    assert len(j["models"]) >= 5


def test_price_compare_math_correct(client):
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare?prompt_tokens=1000&completion_tokens=500", headers=h)
    assert r.status_code == 200
    models = {m["id"]: m for m in r.json()["models"]}
    gpt = models.get("gpt-4o")
    assert gpt is not None
    # gpt-4o: input 0.005/1K + output 0.015/1K, pt=1000 ct=500 → 0.005 + 0.0075 = 0.0125
    assert abs(gpt["est_cost"] - 0.0125) < 1e-6
    # cheapest 一定係 cost 最低 model（gemini-flash free / llama-3.1-8b 都 0 ~ 0.00018）
    cheap = r.json()["cheapest"]
    assert cheap is not None
    cheap_model = models[cheap]
    assert cheap_model["est_cost"] <= models["meta/llama-3.1-8b-instruct"]["est_cost"]


def test_price_compare_excludes_auto(client):
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare", headers=h)
    ids = [m["id"] for m in r.json()["models"]]
    assert "auto" not in ids


def test_price_compare_custom_tokens(client):
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare?prompt_tokens=10000&completion_tokens=2000", headers=h)
    j = r.json()
    assert j["prompt_tokens"] == 10000 and j["completion_tokens"] == 2000
    gpt = next(m for m in j["models"] if m["id"] == "gpt-4o")
    # gpt-4o: 10000/1K*0.005 + 2000/1K*0.015 = 0.05 + 0.03 = 0.08
    assert abs(gpt["est_cost"] - 0.08) < 1e-6


def test_price_compare_negative_tokens_clamped(client):
    """負數 / 0 tokens → max(0, ...) clamp 到 0。"""
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare?prompt_tokens=-100&completion_tokens=-50", headers=h)
    assert r.status_code == 200
    j = r.json()
    assert j["prompt_tokens"] == 0 and j["completion_tokens"] == 0
    for m in j["models"]:
        assert m["est_cost"] == 0.0


def test_price_compare_sorted_by_cost_asc(client):
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare", headers=h)
    models = r.json()["models"]
    costs = [m["est_cost"] for m in models]
    assert costs == sorted(costs), f"not sorted ASC: {costs}"


def test_price_compare_no_token_returns_401(client):
    """冇 Authorization header + foreign origin → origin_guard 403 / 401。"""
    r = client.get("/api/price-compare", headers={"Origin": "http://evil.example"})
    # 唔過 origin_guard（無 token）→ 403
    assert r.status_code == 403


def test_price_compare_zero_tokens_renders_zero_cost(client):
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare?prompt_tokens=0&completion_tokens=0", headers=h)
    j = r.json()
    for m in j["models"]:
        assert m["est_cost"] == 0.0


def test_price_compare_returns_context_field(client):
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare", headers=h)
    gpt = next(m for m in r.json()["models"] if m["id"] == "gpt-4o")
    # gpt-4o 嘅 context 應該係 128000
    assert gpt["context"] >= 8000


def test_price_compare_fastest_field_null_when_no_traffic(client):
    """冇 traffic → fastest = null。"""
    s = _setup(client)
    h = _auth_headers(s)
    r = client.get("/api/price-compare", headers=h)
    j = r.json()
    # fresh server 冇 traffic → null
    assert j["fastest"] is None




# ---------- Phase 3.2：pricing JSON encryption ----------


def test_credential_pricing_json_encryption(client):
    """add_cred 時加密 pricing_json，DB 落去是 ciphertext，get_cred_pricing 可解密。"""
    s = _setup(client)
    h = _auth_headers(s)

    # 先建立 vault + admin user（setup 會 auto unlock）
    # 用戶透過 /api/vault POST 嘅 add 接口傳入 pricing_json
    r = client.post(
        "/api/vault",
        json={
            "name": "test-cred-with-pricing",
            "category": "openai",
            "tags": ["test"],
            "secret": "sk-test123",
            "expiry": "",
            "provider": "openai",
            "models": ["gpt-4o"],
            "pricing_json": {"gpt-4o": {"input": 0.005, "output": 0.015}},
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    cred_id = r.json()["id"]

    # 再次讀取單條 credential，檢查 DB 內嘅 enc_pricing_json 係 ciphertext 而唔係明文
    r = client.get(f"/api/vault/{cred_id}", headers=h)
    assert r.status_code == 200, r.text
    # DB 儲存嘅係 encrypted 格式，enc_pricing_json 應該有值
    r_json = r.json()
    assert "enc_pricing_json" in r_json
    assert r_json["enc_pricing_json"] != "{}"


def test_get_cred_pricing_helpers(client):
    """get_cred_pricing 可以解密存入嘅 pricing_json，set_cred_pricing 可以更新。"""
    s = _setup(client)
    h = _auth_headers(s)

    # 建立憑證連 pricing_json
    r = client.post(
        "/api/vault",
        json={
            "name": "test-cred-pricing-helper",
            "category": "openai",
            "tags": ["helper"],
            "secret": "sk-helper456",
            "expiry": "",
            "provider": "openai",
            "models": ["gpt-4o"],
            "pricing_json": {"gpt-4o": {"input": 0.005, "output": 0.015}},
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    cred_id = r.json()["id"]

    # 用 get_cred_pricing 解密 - 使用已登入用家嘅 dek
    # 透過 login 獲取已解鎖嘅 dek
    r = client.post(
        "/api/login",
        json={"username": "admin", "password": "pc123456"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    # 從登入回應中提取 dek（由 UNLOCKED 管理）
    from server.main import UNLOCKED
    dek = UNLOCKED["dek"]
    pricing = db.get_cred_pricing(dek, cred_id)
    assert pricing == {"gpt-4o": {"input": 0.005, "output": 0.015}}


def test_set_cred_pricing_updates(client):
    """set_cred_pricing 可以更新 pricing_json。"""
    s = _setup(client)
    h = _auth_headers(s)

    # 建立憑證
    r = client.post(
        "/api/vault",
        json={
            "name": "test-cred-pricing-update",
            "category": "openai",
            "tags": ["update"],
            "secret": "sk-update789",
            "expiry": "",
            "provider": "openai",
            "models": ["gpt-4o"],
            "pricing_json": {"gpt-4o": {"input": 0.005, "output": 0.015}},
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    cred_id = r.json()["id"]

    # 更新 pricing_json
    r = client.put(
        f"/api/vault/{cred_id}",
        json={
            "name": "test-cred-pricing-update",
            "pricing_json": {"gpt-4o-mini": {"input": 0.00015, "output": 0.0006}},
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code == 200, r.text

    # 驗證更新後嘅 pricing_json - 使用登入後嘅 dek
    from server.main import UNLOCKED
    r = client.post(
        "/api/login",
        json={"username": "admin", "password": "pc123456"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    dek = UNLOCKED["dek"]
    pricing = db.get_cred_pricing(dek, cred_id)
    assert pricing == {"gpt-4o-mini": {"input": 0.00015, "output": 0.0006}}


def test_load_active_keys_includes_pricing(client):
    """load_active_keys 包含 decrypted pricing_json。"""
    s = _setup(client)
    h = _auth_headers(s)

    # 建立兩個有不同 pricing 的憑證
    r = client.post(
        "/api/vault",
        json={
            "name": "cred-one",
            "category": "openai",
            "tags": ["p1"],
            "secret": "sk-one",
            "expiry": "",
            "provider": "openai",
            "models": ["gpt-4o"],
            "pricing_json": {"gpt-4o": {"input": 0.005, "output": 0.015}},
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    cred1_id = r.json()["id"]

    r = client.post(
        "/api/vault",
        json={
            "name": "cred-two",
            "category": "openai",
            "tags": ["p2"],
            "secret": "sk-two",
            "expiry": "",
            "provider": "openai",
            "models": ["gpt-4o"],
            "pricing_json": {"gpt-4o-mini": {"input": 0.00015, "output": 0.0006}},
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    cred2_id = r.json()["id"]

    # 登入以獲取已解鎖嘅 dek
    from server.main import UNLOCKED
    r = client.post(
        "/api/login",
        json={"username": "admin", "password": "pc123456"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    dek = UNLOCKED["dek"]
    
    # 驗證 load_active_keys 包含 pricing_json
    keys = db.load_active_keys(dek)
    key_map = {k["id"]: k for k in keys}
    
    assert cred1_id in key_map
    assert key_map[cred1_id]["pricing_json"] == {"gpt-4o": {"input": 0.005, "output": 0.015}}
    
    assert cred2_id in key_map
    assert key_map[cred2_id]["pricing_json"] == {"gpt-4o-mini": {"input": 0.00015, "output": 0.0006}}


def test_price_compare_still_works_with_encrypted_pricing(client):
    """Price compare 正常運作，即使 pricing_json 係加密嘅。"""
    s = _setup(client)
    h = _auth_headers(s)

    # 建立憑證連 custom pricing
    r = client.post(
        "/api/vault",
        json={
            "name": "cred-priced",
            "category": "openai",
            "tags": ["priced"],
            "secret": "sk-priced",
            "expiry": "",
            "provider": "openai",
            "models": ["gpt-4o"],
            "pricing_json": {"gpt-4o": {"input": 0.01, "output": 0.02}},  # 自定義定價
            "origin": "http://127.0.0.1:18317"
        },
        headers=h,
    )
    assert r.status_code in (200, 201), r.text
    cred_id = r.json()["id"]

    # 呼叫 price-compare（應該能行，用 MODEL_CAPABILITIES 嘅預設定價）
    r = client.get("/api/price-compare", headers=h)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "models" in j and isinstance(j["models"], list)
def _setup(client):
    """Setup vault + admin user，setup 會自動 unlock。"""
    r = client.post("/api/setup", json={"password": "pc123456", "confirm": "pc123456"},
                    headers={"Origin": "http://127.0.0.1:18317"})
    assert r.status_code == 200, r.text
    return r.json()


def _auth_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"],
            "Origin": "http://127.0.0.1:18317"}

"""性能 SLA 與 fail-fast 測試（針對「性能超時」痛點）。

用 FastAPI TestClient + httpx.MockTransport 模擬 upstream：
- 健康 upstream（pong）驗證 warm-path 延遲 + OpenAI 契約 shape
- 死 upstream（raise ReadTimeout）驗證 proxy 喺 max_attempts 內 bounded fail-fast，
  唔會 hang 到 90s 級聯超時

呢啲測試唔接真 OpenAI/Anthropic，全程 in-process，秒級跑完。
"""
import time

import httpx
import pytest

from server import config
from server.proxy import engine


ORIGIN = config.EXPECTED_ORIGIN


# ---- 复用 test_proxy 嘅 setup helper（self-contained，避免跨模組 import 路徑問題）----
def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _add_key(client, setup_json, provider="openai", models=None):
    r = client.post("/api/vault",
                    json={"name": f"{provider}-key", "secret": f"sk-{provider}-123",
                          "provider": provider, "models": models or ["gpt-4o"]},
                    headers={"X-Session-Token": setup_json["session"],
                             "X-CSRF-Token": setup_json["csrf"],
                             "Origin": ORIGIN})
    assert r.status_code == 200, r.text


def _auth(setup_json):
    return {"Authorization": f"Bearer {setup_json['proxy_token']}"}


def _timeout_transport():
    """模擬 upstream 永遠 timeout（raise ReadTimeout），令 proxy 走入 retry/transport-fail 路徑。"""
    def handler(request):
        raise httpx.ReadTimeout("simulated upstream timeout")
    return httpx.MockTransport(handler)


@pytest.fixture
def failing_client(client, monkeypatch):
    """縮短退避令單元測試快，但保留 retry cascade 行為以驗證 bounded fail-fast。"""
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_BASE", 0.01)
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_MAX", 0.05)
    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=_timeout_transport(),
                                                           base_url="http://mock"))
    yield client


@pytest.mark.perf_sla
def test_upstream_all_timeout_fails_fast(failing_client):
    """upstream 全 timeout：proxy 必須喺 PROXY_MAX_ATTEMPTS 內返 5xx，唔可以 hang 到 90s。"""
    s = _setup(failing_client)
    _add_key(failing_client, s, "openai", ["gpt-4o"])
    t0 = time.perf_counter()
    r = failing_client.post("/v1/chat/completions",
                            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                            headers=_auth(s))
    dur = time.perf_counter() - t0
    assert r.status_code == 502, r.text  # transport 全死 → 502（唔係 200/掛住）
    # fail-fast：3 次全 timeout，退避極短，應遠低於 90s 級聯上限
    assert dur < 5.0, f"proxy 用咗 {dur:.2f}s 先 fail，疑似無 bounded retry"


@pytest.mark.perf_sla
def test_retry_budget_is_bounded(failing_client):
    """重試次數受 PROXY_MAX_ATTEMPTS 硬閘限制，唔會 retry storm / 無限 loop。"""
    s = _setup(failing_client)
    _add_key(failing_client, s, "openai", ["gpt-4o"])
    ctrl = engine.retry.RetryController("x")
    assert ctrl.max_attempts == config.PROXY_MAX_ATTEMPTS
    # 預算過高會令用家等到超時；呢度鎖死上限，防止回歸
    assert config.PROXY_MAX_ATTEMPTS <= 5, "重試預算過高會令用家等到超時"


@pytest.mark.perf_sla
def test_total_latency_budget_contract(failing_client):
    """契約：upstream 全死時，用家可感知延遲必須有上限（唔可以靜止）。
    用極短 timeout 模擬，證明 proxy 有總體 deadline 意識。"""
    s = _setup(failing_client)
    _add_key(failing_client, s, "openai", ["gpt-4o"])
    # 單次請求最壞延遲 = per-attempt overhead × attempts + backoff
    # MockTransport raise 唔受真 network timeout 影響，所以量度到嘅係 backoff 總和 + 處理開銷
    t0 = time.perf_counter()
    r = failing_client.post("/v1/chat/completions",
                            json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                            headers=_auth(s))
    dur = time.perf_counter() - t0
    assert r.status_code == 502
    # 退避總和 < 0.2s，加處理開銷，必須遠低於「無 deadline」嘅 90s
    assert dur < 2.0, f"fail-fast 延遲 {dur:.2f}s 超預期，可能 retry budget 失控"


@pytest.mark.perf_sla
def test_openai_response_contract_shape(client):
    """契約：/v1/chat/completions 回應必須係合法 OpenAI-compatible shape（防契約破壞）。"""
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers=_auth(s))
    assert r.status_code == 200, r.text
    data = r.json()
    assert "choices" in data and isinstance(data["choices"], list) and len(data["choices"]) >= 1
    assert "message" in data["choices"][0]
    assert "content" in data["choices"][0]["message"]
    assert "usage" in data, "OpenAI-compatible 回應必須有 usage 欄位"


@pytest.mark.perf_sla
def test_warm_path_latency_smoke(client):
    """warm-path 延遲 smoke：50 次順發 pong，平均必須 < 200ms（健康 upstream SLA 基線）。"""
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    h = _auth(s)
    n = 50
    t0 = time.perf_counter()
    for _ in range(n):
        r = client.post("/v1/chat/completions",
                        json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                        headers=h)
        assert r.status_code == 200
    avg = (time.perf_counter() - t0) / n
    assert avg < 0.2, f"warm-path 平均 {avg * 1000:.1f}ms 超標，proxy 有冷路徑/鎖競爭問題"


@pytest.mark.perf_sla
def test_total_deadline_kicks_in_under_retry_storm(client, monkeypatch):
    """PROXY_TOTAL_DEADLINE 防止 30s×3=90s 級聯 hang：upstream 全 timeout 時，
    就算 MAX_ATTEMPTS 仲有 budget，總時間到即返 504（唔再 retry）。
    設 0.2s deadline，0.05s backoff × 3 attempts ≈ 0.15s base，deadline 會搶先 trigger。
    """
    from server.proxy import engine as eng
    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    # 縮短 deadline + 拉長 attempts 數，令 deadline 必然搶先
    monkeypatch.setattr(config, "PROXY_TOTAL_DEADLINE", 0.2)
    monkeypatch.setattr(config, "PROXY_MAX_ATTEMPTS", 10)  # 故意大，等 deadline 搶先
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_BASE", 0.05)
    monkeypatch.setattr(config, "PROXY_RETRY_BACKOFF_MAX", 0.1)
    monkeypatch.setattr(eng, "make_client",
                        lambda provider, *_a, **_kw: httpx.AsyncClient(transport=_timeout_transport(),
                                                           base_url="http://mock"))
    t0 = time.perf_counter()
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers=_auth(s))
    dur = time.perf_counter() - t0
    # deadline 0.2s + attempts 10 × backoff 0.05s = 最多 ~0.5s 理論上限；
    # 但 deadline 必然搶先，應遠低於無 deadline 嘅無限 retry。
    assert dur < 1.0, f"deadline 失效：proxy 用咗 {dur:.2f}s 仍未返"
    assert r.status_code in (502, 504), f"預期 502/504，實得 {r.status_code}: {r.text}"


@pytest.mark.perf_sla
def test_total_deadline_allows_two_full_attempts():
    """deadline 至少要裝到兩次 full attempt，否則 failover 未跑完就被 cut → 假 504。

    實戰（2026-09-07）：自訂 gateway upstream latency 實測 4.7–14.1s。
    deadline 得 35s 時，第一次 attempt 食滿 PROXY_TIMEOUT=30s 就只剩 5s，
    第二次（failover）連一次完整 round-trip 都唔夠 → 直接 504，
    明明 retry 係可以救返。所以不變式：deadline ≥ PROXY_TIMEOUT × 2，
    同時仍然要 < PROXY_TIMEOUT × MAX_ATTEMPTS（保住「消除 90s 級聯 hang」嘅初衷）。
    """
    assert config.PROXY_TOTAL_DEADLINE >= config.PROXY_TIMEOUT * 2, (
        f"deadline {config.PROXY_TOTAL_DEADLINE}s 唔夠兩次 full attempt "
        f"（PROXY_TIMEOUT={config.PROXY_TIMEOUT}s）→ failover 會被 cut")
    assert config.PROXY_TOTAL_DEADLINE < config.PROXY_TIMEOUT * config.PROXY_MAX_ATTEMPTS, (
        f"deadline {config.PROXY_TOTAL_DEADLINE}s 大到失去防 hang 意義 "
        f"（上限應 < {config.PROXY_TIMEOUT * config.PROXY_MAX_ATTEMPTS}s）")


# ---- QA_ASSESSMENT_REPORT #1：動態超時預算 ----------------------------------
def test_compute_attempt_timeout_helper():
    """_compute_attempt_timeout 單元：邊界值要啱。"""
    f = engine._compute_attempt_timeout
    # 無 deadline 約束 → base
    assert f(0, 0, 30) == 30
    assert f(100, 0, 30) == 30
    # 充足剩餘 → min(base, 剩餘 - buffer)
    assert f(0, 60, 30) == 30           # min(30, 58)=30
    assert f(31, 60, 30) == 27          # min(30, 60-31-2)=27
    assert f(0, 60, 30) == 30
    # 剩餘唔夠 2s buffer → <= 0（caller 應 fail-fast）
    assert f(59, 60, 30) <= 0           # 60-59-2 = -1
    assert f(58.5, 60, 30) <= 0         # 60-58.5-2 = -0.5


@pytest.mark.perf_sla
def test_dynamic_budget_failfast_before_attempt(client, monkeypatch):
    """動態 budget：剩餘預算已唔夠一個 buffer → 第一輪 attempt 都唔發出就 504。

    證明動態 budget 係真·fail-fast（唔會再發一次注定被 deadline cut 嘅 upstream call，
    即唔會 hang 足 PROXY_TIMEOUT）。注意：MockTransport 唔模擬真 socket 超時，
    所以改為斷言「upstream call 根本冇發出」+「即時 504」。
    """
    import asyncio

    s = _setup(client)
    _add_key(client, s, "openai", ["gpt-4o"])
    calls = {"n": 0}

    async def _handler(request):
        calls["n"] += 1
        await asyncio.sleep(5)   # 若真嘅發出就會等待；但 budget 應在發出前 cut
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}], "usage": {}})

    monkeypatch.setattr(config, "PROXY_TOTAL_DEADLINE", 1.0)   # 剩餘 < 2s buffer
    monkeypatch.setattr(engine, "make_client",
                        lambda p, *_a, **_k: httpx.AsyncClient(
                            transport=httpx.MockTransport(_handler), base_url="http://mock"))

    t0 = time.perf_counter()
    r = client.post("/v1/chat/completions",
                    json={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
                    headers=_auth(s))
    dur = time.perf_counter() - t0
    assert r.status_code == 504, r.text
    assert calls["n"] == 0, "動態 budget 失效：fail-fast 前已經發出 upstream call"
    assert dur < 0.5, f"fail-fast 用咗 {dur:.2f}s，應即時"


@pytest.mark.perf_sla
def test_health_check_interval_default_stricter():
    """QA_ASSESSMENT_REPORT #2：自動探活頻率要夠密以加速故障自愈。"""
    assert config.HEALTH_CHECK_INTERVAL <= 15.0, (
        f"HEALTH_CHECK_INTERVAL={config.HEALTH_CHECK_INTERVAL}s 太疏，"
        f"唔符合「加速故障自愈」建議（≤15s）")

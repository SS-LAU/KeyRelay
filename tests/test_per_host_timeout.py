"""Per-upstream-host timeout override（慢 gateway 專用）—— 2026-10-21 修 504 假死。

背景（實戰 bug）：
  hcnsec（new-api gateway）會派到慢 model。2026-10-21 實測：
      model=auto            → 上游 3.7–6.5s
      DeepSeek-V4-Flash     → 3.9s
      MiniMax-M3.1-Flash    → 2.1s
      glm-5.3-flash         → 37.9s   ← 已經超過全域 PROXY_TIMEOUT=30s
      glm-5.3               → 51.1s   ← 更加爆表
  全域 timeout 30s 係為「正常 provider」設嘅，但 hcnsec 個 gateway 派到慢 model 時
  上游根本冇死，我哋喺佢仲未答完就 cut 咗 → 假 504。
  （52 次 503 係 A 項修嘅 wildcard bug；呢批 504 係 timeout bug，兩者獨立。）

修法：新增 `config.TIMEOUT_BY_HOST`，按 hostname 覆寫 per-attempt timeout + request deadline。
  - 慢 gateway（api.hcnsec.cn）→ attempt 70s / deadline 140s
  - 其餘 host 一律沿用全域 30s / 60s（唔拖慢全部 provider）
  - deadline override 只會「調高」唔會「調低」—— mid-request failover 去快 host 時
    deadline 唔會突然收緊，否則 retry 未跑完就被 cut。

本檔驗證：
  1. `_host_of_key()` 正確抽出 hostname（大小寫、尾斜線、缺 protocol、空白）
  2. `resolve_attempt_budget()`：hcnsec key 攞 override、其他 host 沿用全域
  3. `resolve_request_budget()`：override 只調高唔調低
  4. per-host 不變式：deadline >= attempt × 2、deadline < attempt × MAX_ATTEMPTS
  5. E2E `handle()`：hcnsec key 真係用 70s attempt timeout（唔係 30s）
  6. E2E `handle_stream()`：streaming 路徑一樣用 override
  7. fail-fast 仍然喺 upstream call 之前（唔會白白發一次注定被 cut 嘅 request）
  8. env 覆寫 `KEYRELAY_TIMEOUT_BY_HOST` 正常生效
"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest

from server import config
from server.proxy import engine
from server.proxy.keypool import KeyPool

REPO = Path(__file__).resolve().parents[1]
ORIGIN = {"Origin": "http://127.0.0.1:18317"}
HCNSEC_HOST = "api.hcnsec.cn"


# ---------------- helpers ----------------
class _FakeKey:
    """最細 Key 替身：只需要 endpoint_base_url。"""

    def __init__(self, endpoint_base_url: str = ""):
        self.endpoint_base_url = endpoint_base_url


def _load_pool(keys: list[dict]):
    p = KeyPool()
    p.load(keys)
    engine.POOL = p
    engine.STATE["vault"] = "UNLOCKED"
    engine.STATE["pool_loaded"] = True


def _sse_body() -> bytes:
    return (
        b'data: {"choices":[{"delta":{"content":"ok"}}],'
        b'"usage":{"prompt_tokens":5,"completion_tokens":3}}\n\n'
        b"data: [DONE]\n\n"
    )


def _openai_ok():
    def handler(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "model": "gpt-4o",
            "usage": {"prompt_tokens": 1, "output_tokens": 1},
        })
    return handler


# ==========================================================================
# 1. _host_of_key —— hostname 抽取
# ==========================================================================
@pytest.mark.parametrize("raw,expected", [
    ("https://api.hcnsec.cn", "api.hcnsec.cn"),
    ("https://api.hcnsec.cn/", "api.hcnsec.cn"),
    ("https://api.hcnsec.cn/v1", "api.hcnsec.cn"),
    ("https://API.HCNSEC.CN/v1", "api.hcnsec.cn"),      # 大寫 → 正規化
    ("https://api.hcnsec.cn:443/v1", "api.hcnsec.cn"),   # port 唔算入 hostname
    ("api.hcnsec.cn/v1", "api.hcnsec.cn"),               # 缺 protocol
    ("  https://api.hcnsec.cn  ", "api.hcnsec.cn"),      # 前後空白
    ("", ""),                                            # 空 → 唔套 override
    (None, ""),
])
def test_host_of_key_extracts_hostname(raw, expected):
    got = engine._host_of_key(_FakeKey(raw))
    assert got == expected, f"host 抽取錯：{raw!r} → {got!r}（應為 {expected!r}）"


def test_host_of_key_handles_missing_attribute():
    """key 冇 endpoint_base_url 屬性 → 唔應該 raise（fallback 空字串）。"""

    class _Bare:
        pass

    assert engine._host_of_key(_Bare()) == ""


# ==========================================================================
# 2. resolve_attempt_budget —— 邊啲 host 攞 override
# ==========================================================================
def test_hcnsec_key_gets_override():
    """hcnsec key → 攞 TIMEOUT_BY_HOST 嘅 attempt / deadline。"""
    ov = config.TIMEOUT_BY_HOST[HCNSEC_HOST]
    attempt, deadline = engine.resolve_attempt_budget(_FakeKey("https://api.hcnsec.cn"))
    assert attempt == float(ov["attempt"]), f"attempt 應為 {ov['attempt']}，實得 {attempt}"
    assert deadline == float(ov["deadline"]), f"deadline 應為 {ov['deadline']}，實得 {deadline}"


def test_hcnsec_override_is_longer_than_global():
    """override 必須真係比全域長，否則等於冇修 504。"""
    attempt, deadline = engine.resolve_attempt_budget(_FakeKey("https://api.hcnsec.cn"))
    assert attempt > config.PROXY_TIMEOUT, (
        f"hcnsec attempt {attempt}s 唔長過全域 {config.PROXY_TIMEOUT}s → 慢 model 仍然被 cut")
    assert deadline > config.PROXY_TOTAL_DEADLINE


def test_other_host_keeps_global_budget():
    """非 hcnsec host → 一律沿用全域（唔拖慢全部 provider）。"""
    for raw in ("https://api.anthropic.com", "https://integrate.api.nvidia.com/v1",
                "https://apihub.agnes-ai.com/v1", ""):
        attempt, deadline = engine.resolve_attempt_budget(_FakeKey(raw))
        assert attempt == config.PROXY_TIMEOUT, f"{raw} attempt 應沿用全域"
        assert deadline == config.PROXY_TOTAL_DEADLINE, f"{raw} deadline 應沿用全域"


def test_broken_override_falls_back_to_global(monkeypatch):
    """override 值格式怪（例如字串）→ 唔應該 raise，fallback 去全域。"""
    monkeypatch.setattr(config, "TIMEOUT_BY_HOST",
                        {HCNSEC_HOST: {"attempt": "唔係數字", "deadline": None}})
    attempt, deadline = engine.resolve_attempt_budget(_FakeKey("https://api.hcnsec.cn"))
    assert attempt == config.PROXY_TIMEOUT
    assert deadline == config.PROXY_TOTAL_DEADLINE


def test_zero_override_falls_back_to_global(monkeypatch):
    """override 係 0 / 負數 → 當冇用，fallback 去全域。"""
    monkeypatch.setattr(config, "TIMEOUT_BY_HOST",
                        {HCNSEC_HOST: {"attempt": 0, "deadline": -5}})
    attempt, deadline = engine.resolve_attempt_budget(_FakeKey("https://api.hcnsec.cn"))
    assert attempt == config.PROXY_TIMEOUT
    assert deadline == config.PROXY_TOTAL_DEADLINE


# ==========================================================================
# 3. resolve_request_budget —— override 只調高唔調低
# ==========================================================================
def test_request_budget_raises_deadline_for_slow_host():
    """慢 host → deadline 由全域調高到 override（解 504 嘅核心）。"""
    ov = config.TIMEOUT_BY_HOST[HCNSEC_HOST]
    attempt, deadline = engine.resolve_request_budget(
        _FakeKey("https://api.hcnsec.cn"), config.PROXY_TOTAL_DEADLINE)
    assert attempt == float(ov["attempt"])
    assert deadline == float(ov["deadline"])


def test_request_budget_never_lowers_deadline(monkeypatch):
    """override 細過現有 deadline → 唔會收緊（mid-request failover 安全）。"""
    monkeypatch.setattr(config, "TIMEOUT_BY_HOST",
                        {HCNSEC_HOST: {"attempt": 10.0, "deadline": 12.0}})
    _attempt, deadline = engine.resolve_request_budget(
        _FakeKey("https://api.hcnsec.cn"), config.PROXY_TOTAL_DEADLINE)
    assert deadline == config.PROXY_TOTAL_DEADLINE, (
        f"deadline 被收緊到 {deadline}s，failover 去快 host 時會被 cut")


def test_request_budget_keeps_already_raised_deadline(monkeypatch):
    """已經調高咗（第一次 attempt 用 hcnsec）→ 第二次 failover 去快 host 都唔縮返。"""
    monkeypatch.setattr(config, "TIMEOUT_BY_HOST", {})
    _attempt, deadline = engine.resolve_request_budget(
        _FakeKey("https://api.hcnsec.cn"), 140.0)
    assert deadline == 140.0


# ==========================================================================
# 4. per-host 不變式
# ==========================================================================
def test_per_host_invariants_hold():
    """每個 host override 都要滿足：
       deadline >= attempt × 2      → 保住兩次 full attempt（failover 唔會被 cut）
       deadline <  attempt × MAX_ATTEMPTS → 保住「消除級聯 hang」嘅初衷
    """
    for host, ov in config.TIMEOUT_BY_HOST.items():
        attempt = float(ov["attempt"])
        deadline = float(ov["deadline"])
        assert deadline >= attempt * 2, (
            f"{host}: deadline {deadline}s 唔夠兩次 full attempt "
            f"（attempt={attempt}s）→ failover 未跑完就會被 cut")
        assert deadline < attempt * config.PROXY_MAX_ATTEMPTS, (
            f"{host}: deadline {deadline}s 大過 attempt×MAX_ATTEMPTS="
            f"{attempt * config.PROXY_MAX_ATTEMPTS}s → 失去防 hang 意義")


def test_global_invariants_still_hold():
    """全域 timeout 參數唔准被今次改動搞壞（test_perf_sla.py 鎖住嘅唔變式）。"""
    assert config.PROXY_TOTAL_DEADLINE >= config.PROXY_TIMEOUT * 2
    assert config.PROXY_TOTAL_DEADLINE < config.PROXY_TIMEOUT * config.PROXY_MAX_ATTEMPTS
    assert config.PROXY_TIMEOUT == 30.0, "全域 PROXY_TIMEOUT 唔應該被 per-host 機制改動"


# ==========================================================================
# 5. E2E handle() —— hcnsec key 真係用 override
# ==========================================================================
def test_handle_uses_host_override_timeout(monkeypatch):
    """E2E：hcnsec key → upstream call 收到嘅 timeout 應該係 override（70s），唔係全域 30s。

    驗證方法：httpx MockTransport 會將 per-request timeout 放喺 request.extensions，
    我哋喺 handler 入面讀返出嚟。
    """
    _load_pool([{"id": 6, "name": "hc", "provider": "anthropic", "secret": "sk-hc",
                 "models": ["auto"], "endpoint_base_url": "https://api.hcnsec.cn"}])
    seen: list[dict] = []

    def handler(request):
        seen.append(dict(request.extensions))
        return httpx.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant",
            "model": "auto", "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "stop_reason": "end_unchanged",
        })

    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *a, **kw: httpx.AsyncClient(
                            transport=httpx.MockTransport(handler), base_url="http://mock"))
    asyncio.run(engine.handle("anthropic", {"model": "auto", "max_tokens": 64,
                                            "messages": [{"role": "user", "content": "hi"}]}))
    assert seen, "upstream 應該收到 request"
    got = seen[0].get("timeout", {})
    expected = float(config.TIMEOUT_BY_HOST[HCNSEC_HOST]["attempt"])
    assert got.get("read") == expected, (
        f"upstream 收到 timeout {got}，應為 override {expected}s"
        f"（全域 {config.PROXY_TIMEOUT}s 會令慢 model 假 504）")


def test_handle_non_hcnsec_host_keeps_global_timeout(monkeypatch):
    """E2E：非 hcnsec host → upstream 仍然收到全域 30s（冇拖慢全部）。"""
    _load_pool([{"id": 1, "name": "oai", "provider": "openai", "secret": "sk-1",
                 "models": ["gpt-4o"], "endpoint_base_url": "https://api.openai.com/v1"}])
    seen: list[dict] = []

    def handler(request):
        seen.append(dict(request.extensions))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}], "model": "gpt-4o",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })

    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *a, **kw: httpx.AsyncClient(
                            transport=httpx.MockTransport(handler), base_url="http://mock"))
    asyncio.run(engine.handle("openai", {"model": "gpt-4o",
                                         "messages": [{"role": "user", "content": "hi"}]}))
    assert seen
    got = seen[0].get("timeout", {})
    assert got.get("read") == config.PROXY_TIMEOUT, f"應沿用全域 {config.PROXY_TIMEOUT}s，實得 {got}"


# ==========================================================================
# 6. E2E handle_stream() —— streaming 一樣用 override
# ==========================================================================
def test_handle_stream_uses_host_override_timeout(monkeypatch):
    """E2E streaming：hcnsec key → SSE upstream call 收到 override timeout。"""
    _load_pool([{"id": 6, "name": "hc", "provider": "openai", "secret": "sk-hc",
                 "models": ["gpt-4o"], "endpoint_base_url": "https://api.hcnsec.cn"}])
    seen: list[dict] = []

    def handler(request):
        seen.append(dict(request.extensions))
        return httpx.Response(200, content=_sse_body(),
                              headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *a, **kw: httpx.AsyncClient(
                            transport=httpx.MockTransport(handler), base_url="http://mock"))

    async def _run():
        async for _chunk in engine.handle_stream(
                "openai", {"model": "gpt-4o", "stream": True,
                           "messages": [{"role": "user", "content": "hi"}]}):
            pass

    asyncio.run(_run())
    assert seen, "upstream 應該收到 SSE request"
    got = seen[0].get("timeout", {})
    expected = float(config.TIMEOUT_BY_HOST[HCNSEC_HOST]["attempt"])
    assert got.get("read") == expected, (
        f"streaming upstream 收到 timeout {got}，應為 override {expected}s")


# ==========================================================================
# 7. fail-fast 仍然喺 upstream call 之前
# ==========================================================================
def test_failfast_still_precedes_upstream_call(monkeypatch):
    """重排（budget 由 loop 開頭搬到揀 key 之後）唔可以令 fail-fast 失效。

    即係：deadline 剩餘唔夠 buffer → upstream call 根本唔應該發出。
    """
    _load_pool([{"id": 6, "name": "hc", "provider": "anthropic", "secret": "sk-hc",
                 "models": ["auto"], "endpoint_base_url": "https://api.hcnsec.cn"}])
    calls = {"n": 0}

    async def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json={"content": [{"type": "text", "text": "x"}]})

    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *a, **kw: httpx.AsyncClient(
                            transport=httpx.MockTransport(handler), base_url="http://mock"))
    # deadline 剩餘 < 2s buffer → 動態預算判定「唔值得再發一次 call」。
    # （注意：deadline=0 唔得 —— 0 嘅語意係「停用 deadline 檢查」，會照發。）
    monkeypatch.setattr(config, "TIMEOUT_BY_HOST",
                        {HCNSEC_HOST: {"attempt": 70.0, "deadline": 1.0}})
    monkeypatch.setattr(config, "PROXY_TOTAL_DEADLINE", 1.0)

    with pytest.raises(engine.ProxyError) as ei:
        asyncio.run(engine.handle("anthropic", {"model": "auto", "max_tokens": 64,
                                                "messages": [{"role": "user", "content": "hi"}]}))
    assert ei.value.status in (502, 504), ei.value
    assert calls["n"] == 0, "fail-fast 失效：upstream call 已經發出"


def test_failfast_precedes_upstream_call_in_stream(monkeypatch):
    """Streaming 路徑同樣：fail-fast 之前唔應該發出 upstream call。"""
    _load_pool([{"id": 6, "name": "hc", "provider": "openai", "secret": "sk-hc",
                 "models": ["gpt-4o"], "endpoint_base_url": "https://api.hcnsec.cn"}])
    calls = {"n": 0}

    async def handler(request):
        calls["n"] += 1
        return httpx.Response(200, content=_sse_body(),
                              headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(engine, "make_client",
                        lambda provider, *a, **kw: httpx.AsyncClient(
                            transport=httpx.MockTransport(handler), base_url="http://mock"))
    monkeypatch.setattr(config, "TIMEOUT_BY_HOST",
                        {HCNSEC_HOST: {"attempt": 70.0, "deadline": 1.0}})
    monkeypatch.setattr(config, "PROXY_TOTAL_DEADLINE", 1.0)

    async def _run():
        return [c async for c in engine.handle_stream(
            "openai", {"model": "gpt-4o", "stream": True,
                       "messages": [{"role": "user", "content": "hi"}]})]

    chunks = asyncio.run(_run())
    assert chunks, "應該 yield 一個 SSE error"
    body = b"".join(chunks).decode("utf-8", "replace")
    assert "504" in body, f"應回 504，實得 {body[:200]!r}"
    assert calls["n"] == 0, "streaming fail-fast 失效：upstream call 已經發出"


# ==========================================================================
# 8. env 覆寫
# ==========================================================================
# ⚠️ 實戰教訓（2026-10-21 事故）：呢個測試**唔可以用 importlib.reload(config)**。
#    conftest.py 喺 import 時將 `config.DB_PATH` 指去臨時 DB（避免污染真實 vault.db），
#    但 reload(config) 會重執行 config.py，令 DB_PATH 重置返 `data/vault.db`（真實路徑）。
#    之後 conftest 嘅 autouse `_reset` fixture 嘅 clean_state() 就會對**真實 vault.db**
#    做 `DELETE FROM credentials / users / vault_meta / events ...` → 用家真實憑證被清空。
#    （本輪真係發生咗，7 條 credential 消失，靠 raw page 掃描搶返。）
#    解法：env 解析要測，就用獨立 subprocess 跑（唔會污染父進程嘅 config 狀態）。
def _probe_config_with_env(env_json: str) -> dict:
    """喺獨立 subprocess 入面 import config，回傳 TIMEOUT_BY_HOST 嘅關鍵值。"""
    import subprocess
    script = (
        "import json, server.config as c;"
        "d = c.TIMEOUT_BY_HOST.get('api.hcnsec.cn') or {};"
        "print(json.dumps({'attempt': d.get('attempt'), 'deadline': d.get('deadline'),"
        " 'has_host': 'api.hcnsec.cn' in c.TIMEOUT_BY_HOST}))"
    )
    env = dict(os.environ)
    env["KEYRELAY_TIMEOUT_BY_HOST"] = env_json
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    out = subprocess.run([sys.executable, "-c", script], cwd=str(REPO), env=env,
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, f"subprocess 失敗：{out.stderr[-500:]}"
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_env_override_parses_json():
    """KEYRELAY_TIMEOUT_BY_HOST 應可以覆寫預設。"""
    got = _probe_config_with_env(
        json.dumps({"api.hcnsec.cn": {"attempt": 90, "deadline": 180}}))
    assert got["has_host"]
    assert got["attempt"] == 90, got
    assert got["deadline"] == 180, got


def test_env_override_bad_json_does_not_crash():
    """壞 JSON 唔應該令 server 起唔到（用預設值繼續行）。"""
    got = _probe_config_with_env("{唔係 json")
    assert got["has_host"], "壞 JSON 應該被忽略，保留預設 host"
    assert got["attempt"] == 70.0, f"應該用預設值（{got}）"
    assert got["deadline"] == 140.0, f"應該用預設值（{got}）"

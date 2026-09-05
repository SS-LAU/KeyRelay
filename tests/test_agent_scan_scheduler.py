"""B6 · Agent 自動掃描排程成熟度測試。

對真碼核對發現舊碼兩個問題，呢組測試守住佢哋唔好返嚟：
  1. `GET /api/agents/scan-status` 用 `'_last_agent_scan' in dir()` ——
     `dir()` 無參數**淨列 local scope**，而 `_last_agent_scan` 係 module global
     → 恆 False → `last_scanned_at` **永遠返 0**（明明掃過都話未掃過）。
  2. `_agent_scan_loop` 失敗（except: pass）之後照 update `_last_agent_scan`
     → `last_scanned_at` 呃人（掃描失敗當成功）。

B6 加嘅嘢：
  - `run_agent_scan_guarded()`：並發保護（threading.Lock，拎唔到 → skipped）
  - 如實記 `last_success_at` / `last_attempt_at` / `last_error` / `consecutive_failures`
  - 失敗指數退避 `_next_scan_delay()`（上限 10 分鐘），成功即恢復
  - 手動 scan 同排程共用 guarded → 手動掃描都會 update scan-status
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pytest
from fastapi.testclient import TestClient

from server import config, db
import server.main as _m

ORIGIN = _m.config.EXPECTED_ORIGIN

# capture 真·Client（import 時），避免 patch httpx.Client 後 factory 遞歸
_REAL_CLIENT = httpx.Client


# ------------------------------------------------------------------ helpers

def _patch_httpx(monkeypatch, handler):
    """將 _probe_agent 內嘅 httpx.Client 換成 MockTransport，唔出真·網。"""
    def factory(**kwargs):
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), trust_env=False,
                            timeout=3.0, follow_redirects=False)
    monkeypatch.setattr(_m.httpx, "Client", factory)


def _ok_handler(request):
    return httpx.Response(200, json={})


@pytest.fixture
def scan_state(monkeypatch):
    """清晒掃描狀態 + 停用背景排程。

    `_agent_scan_state` 係 module global，唔清會跨 test 污染；
    而 `AGENT_SCAN_ENABLED` 默認開，TestClient 一入 context（lifespan）排程就會
    **立即掃一次**，令「掃描前 last_scanned_at == 0」之類嘅斷言變得不確定。
    """
    monkeypatch.setattr(config, "AGENT_SCAN_ENABLED", False)
    _m._agent_scan_state.update({
        "running": False, "last_attempt_at": 0.0, "last_success_at": 0.0,
        "last_duration_ms": 0, "last_error": None, "consecutive_failures": 0,
        "last_summary": None, "last_scanned_by": None,
    })
    # 確保 lock 冇被上一個 test 扣住
    if _m._agent_scan_lock.locked():
        _m._agent_scan_lock.release()
    yield _m._agent_scan_state


def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], "Origin": ORIGIN}


def _clear_agents():
    with db._conn() as c:
        c.execute("DELETE FROM agents")


def _add_agent(c, h, name, url="https://x.com/v1"):
    r = c.post("/api/agents", json={"name": name, "type": "custom", "api_base_url": url},
               headers=h)
    assert r.status_code == 200, r.text
    return r.json().get("id")


def _client():
    return TestClient(_m.app, base_url=ORIGIN)


# ------------------------------------------------------------------ bug 1：last_scanned_at 恆 0

def test_scan_status_reports_real_timestamp_after_scan(monkeypatch, scan_state):
    """回歸測試（舊 bug）：掃完之後 last_scanned_at 一定要 > 0，唔可以係 0。"""
    _patch_httpx(monkeypatch, _ok_handler)
    with _client() as c:
        s = _setup(c)
        h = _admin_headers(s)
        _clear_agents()
        _add_agent(c, h, "a1")

        assert c.get("/api/agents/scan-status", headers=h).json()["last_scanned_at"] == 0
        c.get("/api/agents/scan", headers=h)
        after = c.get("/api/agents/scan-status", headers=h).json()

        assert after["last_scanned_at"] > 0, "掃完仲話未掃過（舊 bug 返嚟）"
        assert after["last_scanned_by"] == "manual"     # 手動掃描都要 update 狀態
        assert after["last_duration_ms"] >= 0
        assert after["last_error"] is None


def test_scan_status_shape(scan_state):
    with _client() as c:
        s = _setup(c)
        body = c.get("/api/agents/scan-status", headers=_admin_headers(s)).json()
    for k in ("enabled", "scan_interval", "running", "scanner_alive", "last_scanned_at",
              "last_attempt_at", "last_duration_ms", "last_error", "consecutive_failures",
              "next_delay", "last_scanned_by", "summary"):
        assert k in body, f"scan-status 缺欄位：{k}"


# ------------------------------------------------------------------ bug 2：失敗唔可以扮成功

def test_failure_recorded_honestly(monkeypatch, scan_state):
    def boom():
        raise RuntimeError("db locked")

    monkeypatch.setattr(_m, "run_agent_scan_once", boom)
    with pytest.raises(RuntimeError):
        _m.run_agent_scan_guarded("manual")

    assert scan_state["last_error"] == "db locked"
    assert scan_state["consecutive_failures"] == 1
    assert scan_state["last_attempt_at"] > 0
    assert scan_state["last_success_at"] == 0      # 失敗唔可以推進「上次成功」
    assert scan_state["running"] is False          # lock 一定要釋放


def test_failure_does_not_advance_last_scanned_at(monkeypatch, scan_state):
    """scan-status 角度：失敗之後 last_scanned_at 要停留喺上次成功時間。"""
    _patch_httpx(monkeypatch, _ok_handler)
    with _client() as c:
        s = _setup(c)
        h = _admin_headers(s)
        _clear_agents()
        _add_agent(c, h, "a1")
        c.get("/api/agents/scan", headers=h)
        good = c.get("/api/agents/scan-status", headers=h).json()["last_scanned_at"]
        assert good > 0

        monkeypatch.setattr(_m, "run_agent_scan_once", lambda: (_ for _ in ()).throw(
            RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            _m.run_agent_scan_guarded("manual")

        after = c.get("/api/agents/scan-status", headers=h).json()
        assert after["last_scanned_at"] == good    # 冇推進
        assert after["last_error"] == "boom"
        assert after["consecutive_failures"] == 1


# ------------------------------------------------------------------ 退避

def test_backoff_grows_then_caps(monkeypatch, scan_state):
    monkeypatch.setattr(config, "AGENT_SCAN_INTERVAL", 60.0)
    scan_state["consecutive_failures"] = 0
    assert _m._next_scan_delay() == 60.0
    scan_state["consecutive_failures"] = 1
    assert _m._next_scan_delay() == 120.0
    scan_state["consecutive_failures"] = 2
    assert _m._next_scan_delay() == 240.0
    scan_state["consecutive_failures"] = 99
    assert _m._next_scan_delay() == 600.0          # 上限 10 分鐘


def test_success_resets_backoff(monkeypatch, scan_state):
    _patch_httpx(monkeypatch, _ok_handler)
    monkeypatch.setattr(config, "AGENT_SCAN_INTERVAL", 60.0)
    scan_state["consecutive_failures"] = 3
    scan_state["last_error"] = "old failure"

    with _client() as c:
        s = _setup(c)
        h = _admin_headers(s)
        _clear_agents()
        _add_agent(c, h, "a1")
        res = _m.run_agent_scan_guarded("manual")

    assert "skipped" not in res
    assert scan_state["consecutive_failures"] == 0
    assert scan_state["last_error"] is None
    assert _m._next_scan_delay() == 60.0


# ------------------------------------------------------------------ 並發保護

def test_concurrent_scan_is_skipped(monkeypatch, scan_state):
    """上一次掃描仲未完 → skipped，唔好疊住掃。"""
    _m._agent_scan_lock.acquire()
    try:
        res = _m.run_agent_scan_guarded("manual")
        assert res["skipped"] is True
        assert res["running"] is True
    finally:
        _m._agent_scan_lock.release()

    _patch_httpx(monkeypatch, _ok_handler)
    with _client() as c:
        s = _setup(c)
        h = _admin_headers(s)
        _clear_agents()
        assert "skipped" not in _m.run_agent_scan_guarded("manual")


# ------------------------------------------------------------------ summary 計數

def test_scan_summary_counts_statuses(monkeypatch, scan_state):
    """connected / degraded / misconfigured 各一 → summary 要數得啱。"""
    def handler(request):
        # host 含 "good" → 200（connected）；否則 500（degraded）
        if "good" in request.url.host:
            return httpx.Response(200, json={})
        return httpx.Response(500, json={})

    _patch_httpx(monkeypatch, handler)
    with _client() as c:
        s = _setup(c)
        h = _admin_headers(s)
        _clear_agents()
        _add_agent(c, h, "ok1", url="https://good.example.com/v1")
        _add_agent(c, h, "bad1", url="https://bad.example.com/v1")
        _add_agent(c, h, "cfg1", url="")            # 冇 URL → misconfigured

        res = c.get("/api/agents/scan", headers=h).json()

    assert res["summary"] == {"total": 3, "connected": 1, "degraded": 1,
                              "error": 0, "misconfigured": 1}
    assert res["scanned_by"] == "manual"
    assert scan_state["last_summary"]["total"] == 3


# ------------------------------------------------------------------ 授權

def test_scan_status_requires_auth(scan_state):
    with _client() as c:
        assert c.get("/api/agents/scan-status", headers={"Origin": ORIGIN}).status_code == 401

"""Phase 2：路由策略（SelectionPolicy）+ 填滿優先（FILL）+ /api/settings 持久化"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from server.proxy.keypool import KeyPool, SelectionPolicy
from server.proxy.router import Router
from server.main import app
from server.proxy import engine as _eng

ORIGIN = {"Origin": "http://127.0.0.1:18317"}


# ---------------- SelectionPolicy 枚舉 ----------------
def test_policy_from_str_and_values():
    assert SelectionPolicy.from_str("fill") == SelectionPolicy.FILL
    assert SelectionPolicy.from_str("bogus") == SelectionPolicy.ROUND_ROBIN  # 無效→預設
    assert SelectionPolicy.from_str(None) == SelectionPolicy.ROUND_ROBIN
    vals = SelectionPolicy.all_values()
    assert set(vals) == {"round_robin", "weighted", "least_failure", "failover", "fill", "cost"}


# ---------------- KeyPool.select_sync ----------------
def _pool_two_openai(priority_map=None, fail_map=None, succ_map=None):
    base = [
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1", "models": ["gpt-4o"]},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2", "models": ["gpt-4o"]},
    ]
    for i, k in enumerate(base, start=1):
        if priority_map:
            k["priority"] = priority_map.get(i, 0)
        if fail_map:
            k["failure_count"] = fail_map.get(i, 0)
        if succ_map:
            k["success_count"] = succ_map.get(i, 0)
    p = KeyPool()
    p.load(base)
    return p


def test_keypool_model_filter():
    p = KeyPool()
    p.load([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1", "models": ["gpt-4o"]},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2", "models": ["gpt-4o-mini"]},
    ])
    sel = p.select_sync(SelectionPolicy.ROUND_ROBIN, provider="openai", model="gpt-4o")
    assert sel is not None and sel.key_id == 1
    sel2 = p.select_sync(SelectionPolicy.ROUND_ROBIN, provider="openai", model="gpt-4o-mini")
    assert sel2.key_id == 2
    # model 唔匹配 → None
    assert p.select_sync(SelectionPolicy.ROUND_ROBIN, provider="openai", model="claude-x") is None


def test_keypool_fill_picks_least_used():
    p = _pool_two_openai(succ_map={1: 100, 2: 0})
    sel = p.select_sync(SelectionPolicy.FILL, provider="openai", model="gpt-4o")
    assert sel.key_id == 2  # 最空嘅 k2


def test_keypool_failover_by_priority():
    p = _pool_two_openai(priority_map={1: 5, 2: 0})
    sel = p.select_sync(SelectionPolicy.FAILOVER, provider="openai", model="gpt-4o")
    assert sel.key_id == 2  # priority 細 = 首選


def test_keypool_weighted_favors_heavy():
    p = KeyPool()
    p.load([
        {"id": 1, "name": "k1", "provider": "openai", "secret": "s1", "models": ["gpt-4o"], "weight": 3},
        {"id": 2, "name": "k2", "provider": "openai", "secret": "s2", "models": ["gpt-4o"], "weight": 1},
    ])
    counts = {1: 0, 2: 0}
    for _ in range(8):
        sel = p.select_sync(SelectionPolicy.WEIGHTED, provider="openai", model="gpt-4o")
        counts[sel.key_id] += 1
    assert counts[1] > counts[2]  # weight 3 應該多過 weight 1


# ---------------- Router 委派 ----------------
def test_router_delegates_to_pool_policy():
    p = _pool_two_openai(fail_map={1: 5, 2: 0})
    r = Router(p, policy=SelectionPolicy.LEAST_FAILURE)
    dec = r.select_model_and_key(requested_model="gpt-4o", preferred_provider="openai")
    assert dec is not None
    assert dec.selected_key.id == 2  # failure_count 最少
    assert "least_failure" in dec.reason


def test_router_cost_policy_uses_cost_sort():
    # 兩條 key 同 model（cost 相同）→ tie-break 用 −priority（priority 大嘅排前）
    p = _pool_two_openai(priority_map={1: 0, 2: 1})
    r = Router(p, policy=SelectionPolicy.COST)
    dec = r.select_model_and_key(requested_model="gpt-4o", preferred_provider="openai")
    assert dec is not None
    assert dec.selected_key.id == 2  # cost tie → −priority → priority=1（k2）排前


# ---------------- /api/settings 持久化 + runtime 切換 ----------------
def _setup_admin(client):
    r = client.post(
        "/api/setup",
        json={"password": "TestAdmin123", "confirm": "TestAdmin123", "username": "admin"},
        headers=ORIGIN,
    )
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['session']}", "Origin": ORIGIN["Origin"]}


def test_settings_get_includes_policy():
    client = TestClient(app)
    h = _setup_admin(client)
    r = client.get("/api/settings", headers=h)
    assert r.status_code == 200
    assert r.json()["selection_policy"] == "round_robin"


def test_settings_patch_policy_persists_and_applies():
    client = TestClient(app)
    h = _setup_admin(client)
    # 改 fill
    r = client.patch("/api/settings", json={"selection_policy": "fill"}, headers=h)
    assert r.status_code == 200
    assert r.json()["selection_policy"] == "fill"
    # GET 反映
    r2 = client.get("/api/settings", headers=h)
    assert r2.json()["selection_policy"] == "fill"
    # engine effective 更新
    assert _eng.EFFECTIVE_POLICY == SelectionPolicy.FILL
    # 無效值 → 400
    r3 = client.patch("/api/settings", json={"selection_policy": "nope"}, headers=h)
    assert r3.status_code == 400
    # 還原
    client.patch("/api/settings", json={"selection_policy": "round_robin"}, headers=h)
    assert _eng.EFFECTIVE_POLICY == SelectionPolicy.ROUND_ROBIN

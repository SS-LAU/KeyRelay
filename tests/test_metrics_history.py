"""Phase 3.2: metrics history (persisted snapshots) tests."""
import pytest

from server import db


def _clean_snapshots():
    """清除 metrics_snapshots 表数据，保证测试隔离."""
    from datetime import datetime, timezone
    with db._conn() as c:
        c.execute("DELETE FROM metrics_snapshots")


def test_write_snapshot_and_read_back(_reset):
    _clean_snapshots()
    db.init_db()
    """write_snapshot 寫入後 get_metrics_history 可讀返完整 record."""
    snap = {
        "total_requests": 100,
        "success_count": 90,
        "failure_count": 10,
        "tokens": {"prompt": 500, "completion": 300, "total": 800, "requests_with_tokens": 80},
        "cost_usd": 0.001234,
        "latency_ms": {"avg": 120.5, "p50": 100.0, "p95": 250.0, "p99": 400.0, "histogram": {}},
        "by_key": {"1": {"name": "k1", "requests": 50, "success": 45, "failures": 5, "total_tokens": 400, "cost_usd": 0.0006}},
        "by_provider": {"openai": {"requests": 60, "success": 55, "failures": 5, "total_tokens": 500, "cost_usd": 0.0008}},
    }
    # 唔好用寫死日期（time bomb：過咗 7d window 個 test 就爆——實戰 2026-08-17 硬碼喺 8/24 之後就 fail）。
    # 用而家時間，保證 snapshot 永遠喺 7d window 入面。
    from datetime import datetime, timezone
    rowid = db.write_snapshot(bucket="hourly",
                              ts_iso=datetime.now(timezone.utc).isoformat(), snap=snap)
    assert rowid is not None

    hist = db.get_metrics_history(window="7d", granularity="hourly")
    assert hist["window"] == "7d"
    assert hist["granularity"] == "hourly"
    assert len(hist["data"]) == 1
    row = hist["data"][0]
    assert row["total_requests"] == 100
    assert row["cost_usd"] == 0.001234
    assert row["latency_avg_ms"] == 120.5
    assert row["latency_p50"] == 100.0
    assert row["latency_p95"] == 250.0
    assert row["by_key"][0]["key"] == "1"
    assert row["by_provider"][0]["provider"] == "openai"


def test_prune_snapshots_removes_expired(_reset):
    _clean_snapshots()
    db.init_db()
    """write 10 條 hourly rows，其中 2 條 date 早過 7 日，prune 後剩 8."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    for i in range(10):
        ts = (now - timedelta(days=i)).isoformat()
        db.write_snapshot(bucket="hourly", ts_iso=ts, snap={"total_requests": 10})
    deleted = db.prune_snapshots(max_hourly_days=7)
    # i=0..6 (7 rows) 保留, i=7..9 (3 rows) 删除 → deleted == 3
    assert deleted == 3
    hist = db.get_metrics_history(window="30d", granularity="hourly")
    assert len(hist["data"]) == 7


def test_get_metrics_history_empty_returns_zero_data(_reset):
    _clean_snapshots()
    db.init_db()
    hist = db.get_metrics_history(window="24h", granularity="daily")
    assert hist["data"] == []
    assert hist["window"] == "24h"
    assert hist["granularity"] == "daily"


def test_get_metrics_history_window_boundary(_reset):
    _clean_snapshots()
    db.init_db()
    """寫入 31 日前 hourly row，只 30d window 揸到."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    # 写入 31 天前的行
    ts_31 = (now - timedelta(days=31)).isoformat()
    db.write_snapshot(bucket="hourly", ts_iso=ts_31, snap={"total_requests": 5})
    # 写入 1 天前的行
    ts_1 = (now - timedelta(days=1)).isoformat()
    db.write_snapshot(bucket="hourly", ts_iso=ts_1, snap={"total_requests": 10})
    
    h7 = db.get_metrics_history(window="7d", granularity="hourly")
    assert len(h7["data"]) == 1, f"Expected 1 row in 7d window, got {len(h7['data'])}"
    # 31天前 > 30天窗口，所以只有1天前的那行
    h30 = db.get_metrics_history(window="30d", granularity="hourly")
    assert len(h30["data"]) == 1, f"Expected 1 row in 30d window (31d row excluded), got {len(h30['data'])}"

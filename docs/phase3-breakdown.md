# Phase 3 Breakdown — 比價 / 擷取擴展

> 用戶 2026-08-17 確認「本輪唔做」；本文件純拆解，唔做落手。
> 等用戶揀執行先開工。

## 0. 目前 KeyRelay 數據底盤（已具備，唔使新建）

- `events` 表：metadata-only time-series（id, ts, event, key_id, provider, model, status, category, agent_id）
- `server/proxy/metrics.py`：`Metrics` 物件 + snapshot()，已攞到 `total_requests / success / failures / tokens{prompt,completion,total} / cost_usd / latency histogram / by_key / by_provider`
- `server/proxy/router.py`：`MODEL_CAPABILITIES` + `pricing_for(model) → (input, output)` per 1K tokens + NIM 4 條 model 入面
- 既有 routes：`GET /api/metrics`, `GET /api/trends?window=24h|7d|30d`, `GET /api/events?limit=...`
- CSV export 兩個：`/api/export?type=metrics` + `type=events`

**結論**：raw 數據 + pricing + metrics endpoint 全部 ready，Phase 3 係 read-mostly 加工。

---

## 1. 比價（Price Comparison）

### 1.1 目標
「同一段 prompt，邊個 model 最平 / 邊個最貴 / 邊個 latency 最低」—— 用家揀 model 時有 reference。

### 1.2 數據源
- 已有：`MODEL_CAPABILITIES`（input_cost, output_cost, context, providers）
- 需要：每條 model 嘅**實測 avg latency**（從 events 表聚合）

### 1.3 API shape
```http
GET /api/price-compare?prompt_tokens=1000&completion_tokens=500
→ {
  "models": [
    {"id": "gpt-4o",         "est_cost": 0.0125, "input": 0.005/1K, "output": 0.015/1K, "providers": ["openai","custom"], "context": 128000},
    {"id": "claude-sonnet-4-0", "est_cost": 0.0105, ...},
    {"id": "meta/llama-3.1-8b-instruct", "est_cost": 0.00027, ...},
    ...
  ],
  "cheapest": "meta/llama-3.1-8b-instruct",
  "fastest": null  // 由 events 聚合，未實測就 null
}
```

### 1.4 UI
- `renderPriceCompare()` 新增 dashboard 卡片（stat 用量峰之外）
- 表格欄：model / in / out / 預估 cost（按 prompt+completion）/ 支援 providers
- Sort by cost ASC default，可切 latency / context

### 1.5 工作量
- Backend：~150 LOC（router.py 已有 pricing_for，加 SQL 聚合 latency 即可）
- UI：~80 LOC（index.html renderPriceCompare + 連入 dashboard）
- Tests：~8 個 unit（pricing math）+ 3 個 integration
- 估時：**2-3 小時**

### 1.6 風險
- `MODEL_CAPABILITIES` 唔包 NIM / Together / Groq 全部 model → 用家見唔到自己 hosting 嘅 model。要持續維護 entry。
- 真實 latency 要有 traffic 先有意義；fresh vault 永遠顯示 null fastest。

---

## 2. 擷取擴展（Crawl / Periodic Capture）

### 2.1 目標
**定期自動 capture** 各種 metrics snapshot 落 history（每日 / 每小時 ring buffer），畀 dashboard 畫 long-term trend 而唔係 in-memory 統計。

### 2.2 現況差距
- `Metrics` 物件 in-memory，server 重啟 → 數據 0
- 已有 `events` 表可審計，但**唔係 aggregation**：唔能答「過去 7 日每日 cost」
- `/api/trends` 只 in-memory：server 一 lock 數據冇

### 2.3 數據 schema
```sql
CREATE TABLE IF NOT EXISTS metrics_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket TEXT NOT NULL,           -- 'hourly' | 'daily'
    ts TEXT NOT NULL,               -- bucket 起始時間 (ISO)
    total_requests INTEGER, success_count INTEGER, failure_count INTEGER,
    tokens_total INTEGER, cost_usd REAL,
    latency_avg_ms REAL, latency_p50 REAL, latency_p95 REAL,
    by_key_json TEXT, by_provider_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_snapshots_bucket_ts ON metrics_snapshots(bucket, ts);
```

### 2.4 排程
- 每 1 小時：`engine.POOL.take_snapshot()` → 入 metrics_snapshots (bucket='hourly')
- 每日 00:00 UTC：將 24 個 hourly 聚合為 1 個 daily
- Ring buffer：保留 90 日 daily / 7 日 hourly（auto-prune）

### 2.5 API
- `GET /api/metrics/history?window=7d&granularity=daily` → 從 metrics_snapshots 取
- `/api/trends` 改用 history 表 fallback（in-memory → history）

### 2.6 UI
- Trends view 多咗 30d / 90d 選項（依賴 daily snapshot）
- 「since restart」 vs 「lifetime」 toggle

### 2.7 工作量
- Backend：~400 LOC（schema migration + scheduler hook + new routes + history query）
- UI：~100 LOC（granularity selector + chart 改用 history data）
- Tests：~12 unit（bucket aggregation、prune logic）+ 4 integration
- 估時：**5-7 小時**

### 2.8 風險
- DB size：每日 1 row，90 日 = 90 rows × 200 bytes = 18 KB，唔擔心
- Scheduler 喺 lifespan 內啟停，要保證 SIGTERM 唔留爛攤子
- Timezone：bucket 邊度 start？UTC 統一最安全

---

## 3. 兩個 sub-task 嘅依賴 + 建議執行順序

```
比價         ← 完全獨立，可單獨 ship
擷取擴展     ← 完全獨立，可單獨 ship
```

兩個**互不阻塞**。建議：
1. **先做比價**（小、純 read-only、可即刻 deploy 試）
2. **後做擷取**（大、寫新排程、migration 影響 schema）

或者你選擇其中一個先，另一個下一輪。

---

## 4. 我哋要你拍板嘅嘢

請揀以下其中一個：

- **A**：先做比價（推薦——小 + 即時有用）
- **B**：先做擷取擴展（重 long-term 趨勢）
- **C**：兩個一齊做（一輪內，~8-10 小時工作量）
- **D**：其他 sub-task（e.g. PRD §1.8 agent scanner 補完 / Phase 3.3 browser extension 開新 project）

我 A 推薦。

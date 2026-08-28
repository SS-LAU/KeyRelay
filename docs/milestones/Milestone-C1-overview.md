# Milestone C1 — Metrics (Observability / Dashboard Data Source)

**Status**: ✅ COMPLETED (2026-08-13)
**Tests**: 8 PASS (`tests/test_metrics.py`)
**Full Suite**: 80 PASS, 零回退

---

## 交付物

| 檔案 | 用途 |
|------|------|
| `server/proxy/metrics.py` | In-memory metrics collector（thread-safe），module-level 單例 `metrics` |
| `server/proxy/engine.py` | 整合 metrics recording：`handle()` + `handle_stream()` 兩條路徑 |
| `server/main.py` | `GET /api/metrics` endpoint（需 admin session） |
| `tests/test_metrics.py` | 8 條測試（basic counts / failure category / tokens / latency histogram / per-key / per-provider / reset / API endpoint） |
| `tests/conftest.py` | 新增 `clean_state()` 重置 metrics |

---

## Metrics Schema（`GET /api/metrics` 回應）

```json
{
  "total_requests": 42,
  "success_count": 38,
  "failure_count": 4,
  "success_rate": 0.9048,
  "failures_by_category": {
    "auth_error": 1,
    "rate_limit": 2,
    "transport": 1
  },
  "tokens": {
    "prompt": 1250,
    "completion": 890,
    "total": 2140,
    "requests_with_tokens": 38
  },
  "latency_ms": {
    "avg": 142.3,
    "p50": 98.5,
    "p95": 420.1,
    "p99": 890.0,
    "histogram": {
      "<=50ms": 12,
      "50-100ms": 15,
      "100-250ms": 8,
      "250-500ms": 4,
      "500-1000ms": 2,
      "1000-2500ms": 1,
      ">2500ms": 0
    }
  },
  "by_key": {
    "1": {"name": "openai-key", "requests": 25, "success": 23, "failures": 2, "total_tokens": 1200},
    "2": {"name": "anthropic-key", "requests": 17, "success": 15, "failures": 2, "total_tokens": 940}
  },
  "by_provider": {
    "openai": {"requests": 25, "success": 23, "failures": 2, "total_tokens": 1200},
    "anthropic": {"requests": 17, "success": 15, "failures": 2, "total_tokens": 940}
  }
}
```

---

## 設計重點（同 B5 一樣，security-first）

1. **只記 metadata** — `key_id / key_name / provider / status / duration_ms / tokens / failure_category`。  
   **絕不記** `key.secret` / prompt / response / completion / messages / content。

2. **In-memory, thread-safe** — `threading.Lock` 保護 counters/histogram；snapshot 返回 copy，唔阻塞 request path。

3. **Latency histogram** — 固定 7 buckets（50/100/250/500/1000/2500ms），適合 dashboard 畫圖，唔儲 raw samples（省記憶體）。

4. **Per-key / Per-provider breakdown** — 直接支援 dashboard 嘅 provider-key 健康圖。

5. **Failure category** — 用 `FailureClassifier` 歸一化後嘅 category（`auth_error` / `rate_limit` / `transport` / `unknown`），唔落 raw upstream error message。

6. **Token counting** — 只計有 `usage` 欄位嘅成功 response。OpenAI 用 `prompt_tokens/completion_tokens`，Anthropic 用 `input_tokens/output_tokens`，統一轉為 `prompt/completion/total`。

7. **Streaming** — `handle_stream()` 記 duration + 基本 metadata，但 tokens 設為 `None`（streaming partial usage 唔準確）。

8. **Test isolation** — `conftest.clean_state()` 自動重置 metrics，確保測試互不干擾。

---

## 測試覆蓋

| Test | 驗證內容 |
|------|----------|
| `test_metrics_basic_counts` / `test_request_count` | 成功 request 計數、success_rate |
| `test_metrics_failure_category` | 401→auth_error, 429→rate_limit, exception→transport 分類正確 |
| `test_metrics_tokens_recorded` | prompt/completion/total tokens 累加正確（雙 provider 格式兼容） |
| `test_metrics_latency_histogram` | 7 buckets 正確累積、p50/p95/p99 計算 |
| `test_metrics_per_key_and_per_provider` | by_key / by_provider breakdown 正確 |
| `test_metrics_reset` | `reset()` 清空所有狀態 |
| `test_metrics_api_endpoint` | `/api/metrics` 需 admin session、返回完整 schema |

---

## 下一步

- **C2**: Google / Custom provider adapter（過 `test_provider_contract.py`）
- **C3**: Dashboard UI（前端用 `/api/metrics` + `/api/health` 畫圖）

---

## 變更紀錄

- 新增 `server/proxy/metrics.py`（~180 行）
- 修改 `server/proxy/engine.py`：`handle()` + `handle_stream()` 加 metrics recording
- 修改 `server/main.py`：`GET /api/metrics` endpoint
- 新增 `tests/test_metrics.py`（8 tests）
- 修改 `tests/conftest.py`：`clean_state()` 重置 metrics
# Milestone C3 — Dashboard UI（前端消費 `/api/health` + `/api/metrics`）

**Status**: ✅ COMPLETED (2026-08-13)
**Tests**: 6 條 (`test_metrics.py::test_dashboard_*`)，全 suite 86 PASS 零回退

---

## 交付物

| 檔案 | 用途 |
|------|------|
| `static/index.html` | Dashboard view（卡片：Total Keys / Expiring / Proxy Status / Success Rate / Token Usage / Latency Histogram / Provider-Key Grid） |
| `static/app.js` | `loadDashboard()` 同時打 `/api/health` + `/api/metrics`，render 所有卡片 |
| `tests/test_metrics.py` | 新增 6 條 C3 集成測試（C3-1 至 C3-6） |

---

## Dashboard UI 結構

| 區域 | 資料源 | 呈現 |
|------|--------|------|
| **Total Keys** | `/api/health.count` | 大數字卡片 |
| **Expiring (30d)** | `/api/dashboard.expiring` | 大數字卡片 |
| **Proxy Status** | `/api/health.proxy_ready` | 🟢/🔴 燈 + 文字 |
| **Success Rate** | `/api/metrics.success_rate` | % 數字 |
| **Token Usage** | `/api/metrics.tokens` | Prompt / Completion / Total 三行 |
| **Latency (p50/p95/p99)** | `/api/metrics.latency_ms` | 三行數字 |
| **Provider-Key Grid** | `/api/health.keys` + `/api/metrics.by_provider` | 每 key 一行：name / provider / health emoji / success / failures / tokens |

---

## 測試覆蓋（C3-1 至 C3-6）

| Test | 驗證內容 |
|------|----------|
| `test_dashboard_static_files_served` | `/` `/index.html` `/app.js` `/styles.css` 都 200；HTML 有 dashboard 埋點 (`stat-total` `stat-exp`) |
| `test_dashboard_health_endpoint` | `/api/health` 回 `proxy_ready` (bool) / `count` (int) / `keys` (list) |
| `test_dashboard_metrics_endpoint_complete_schema` | `/api/metrics` 包含 9 個 required keys |
| `test_dashboard_frontend_calls_api_endpoints` | `app.js` 有字串 `/api/health` `/api/metrics` / 有 `loadDashboard` function |
| `test_dashboard_health_after_successful_request` | 打過 proxy request 後，health 顯示正確 count / proxy_ready=true |
| `test_dashboard_metrics_after_request` | 打過 request 後，metrics 正確記錄 success_count / tokens / by_provider |

---

## 前端代碼關鍵點（`app.js`）

```javascript
async function loadDashboard() {
  // 並行打三個 endpoint
  const [dash, health, metrics] = await Promise.all([
    api("GET", "/api/dashboard"),
    api("GET", "/api/health"),
    api("GET", "/api/metrics"),
  ]);
  // renderDashboard(dash, health, metrics)
}
```

- 無依賴外部 chart library，純 DOM manipulation
- 所有數字直接用 template literal 寫入，XSS-safe（只渲染數字/受控字串）
- health emoji mapping：`HEALTHY→🟢` `DEGRADED→🟡` `RATE_LIMITED→🟠` `DISABLED→🔴` `UNKNOWN→⚪`

---

## 架構位置

C3 是 **純前端消費現有 API**（`/api/health` 來自 B3，`/api/metrics` 來自 C1），**唔需要新增 backend endpoint**。Dashboard 只是 UI layer，唔破壞 invariants：

- ✅ UI Session ≠ Proxy Token（dashboard 用 session+csrf，proxy 用 proxy token）
- ✅ Key state ≠ Request retry state（dashboard 只顯示，唔寫入）
- ✅ Provider adapter ≠ KeyRelay logic（dashboard 完全唔接觸 adapter）

---

## 下一步

- **C2**: Google / Custom provider adapter（過 `test_provider_contract.py`）
- Phase 2：Smart routing (`/v1/models` 智能分發) / 跨 provider fallback / Cost tracking / Admin multi-user
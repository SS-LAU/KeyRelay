# KeyRelay UI 設計 — API 合約核對報告

> 核對人：ApiTestingExpert ｜ 日期：2026-08-28
> 目的：UI Designer 交付 `keyrelay-ui-prototype.html` + `UI設計方案_CobaltVault2.md`，原型用合成數據，聲稱「接 live 即改由 /api/health、/api/metrics、/api/keys 等取真值」。本報告**獨立對照 `server/main.py` 真·route 與回傳 shape**，核對設計第 9 節的 endpoint mapping 是否準確。
> 準則：唔信 summary，對返真·code。

---

## 一、核對總表

| 設計引用（第 9 節） | 真·route | 狀態 | 正確 mapping |
|---|---|---|---|
| `/api/health` | `main.py:809` `@app.get("/api/health")` | ✅ 存在，回傳 `proxy_ready` + `keys[]`（per-key health） | 正確 |
| `/api/metrics` | `main.py:844` `@app.get("/api/metrics")` | ✅ 存在；回傳 snapshot，**已內嵌 `budget`** | 正確 |
| `/api/dashboard.expiring` | ❌ 無此 route | ✗ 不存在 | 改用 `/api/dashboard`（`main.py:804`），讀其 `expiring` 欄位 |
| `/api/events` | `main.py:1360` `@app.get("/api/events")` | ✅✅ **存在且有完整過濾** | 設計誤判為「缺失」→ 可即接 live |
| `/api/keys` | ❌ 無此 route | ✗ 不存在 | 改用 `/api/vault`（`main.py:885`）取憑證 |
| `/api/agents` | `main.py:1225` `@app.get("/api/agents")` | ✅ 存在 | 正確 |
| `/api/users` | `main.py:516` `@app.get("/api/users")` | ✅ 存在 | 正確 |
| `/api/budget` | `main.py:853` `@app.get("/api/budget")` | ✅ **已存在**（非「未來可接」） | 設計說「真數可接」→ 實際已可接 |

---

## 二、逐項細節（依真·code）

### 1. `/api/events` —— 設計最大誤判 ⚠️
- 真·handler（`main.py:1360`）：
  ```python
  @app.get("/api/events")
  def api_events(limit=50, offset=0, type=None, key_id=None, provider=None, dek=Depends(_auth)):
      return {"events": db.list_events(limit, offset, event_type=type, key_id=key_id, provider=provider)}
  ```
- DB 實際有 `events` 表（vault.db `TABLES` 含 `events`）。
- **結論**：設計第 8 節盲點 #1「無事件時間線源 → 保留真誠空狀態」前提**錯誤**。「最近事件」面板**毋須 placeholder**，可即刻接 `/api/events` 食真值（支援 type / key_id / provider 過濾，有界返回 50 筆）。設計「誠實優先」哲學應改為：直接接 live，只喺 server 未開鎖（503）時才顯空狀態。

### 2. `/api/keys` 不存在 → 憑證源是 `/api/vault`
- 真·handler（`main.py:885`）：`@app.get("/api/vault")` → `{"items": db.list_creds(dek, q, viewer_id, is_admin)}`。
- 憑證表 / 憑證健康 / 憑證「新增·編輯」全部喺 `/api/vault` 家族：
  - `GET /api/vault`（列表，RBAC 由 backend 處理 `is_admin` / `viewer_id`）
  - `POST /api/vault`（新增）
  - `GET/PUT/PATCH/DELETE /api/vault/{cid}`（檢視/編輯/刪除）
  - `GET /api/vault/{cid}/secret`（取明文，需警示勿截圖）
- **結論**：設計第 9 節「憑證 ← /api/keys」要改為 `/api/vault`。設計「下一步 step 3：憑證新增/編輯完整表單」backend **已齊全**，只需 frontend 表單；唔係 API 缺口。

### 3. `/api/dashboard.expiring` 不存在 → Triage 食 `/api/dashboard`
- 真·handler（`main.py:804`）：`return {"total": db.stats_total(), "expiring": db.stats_expiring(30)}`。
- **結論**：Triage「將到期」項直接由 `/api/dashboard.expiring` 欄位（`stats_expiring(30)`）生成，設計 mapping 要改。

### 4. `/api/budget` 已存在 + `/api/metrics` 內嵌 budget
- `main.py:853` `GET /api/budget` → `{"budgets": [{key_id, key_name, limit_usd, used_usd, ...}]}`。
- `main.py:849` `/api/metrics` 回傳前 `snap["budget"] = _budget.tracker.state()`。
- **結論**：預算用量卡可即接（設計說「真數可接 /api/budget」→ 實際已可接，無待補）。

### 5. `/api/health` / `/api/metrics` / `/api/dashboard` 形狀（KPI / 圖表 / Gateway 三態來源）
- `/api/health` → `proxy_ready`(bool)、`count`、`keys[]`（per-key health：`healthy`/`cooldown_until`/`failure_count`）、`scheduler_running`、`last_scheduled_check`、`last_agent_scan`、`agent_scanner_running`、`checkin`（若 `CHECKIN_ENABLED`）。
  → **Gateway 三態推導**：`proxy_ready=False` → 停用(down)；`proxy_ready=True` 但任何 key `failure_count` 高 / cooldown → 降級(deg)；全部 healthy → 運作(ok)。設計三態 LED 有真·依據。
- `/api/metrics` snapshot 欄位（UI 直接消費）：
  ```
  total_requests, success_count, failure_count,
  success_rate (0.0–1.0 float),
  failures_by_category {rate_limit, auth_error, transport, ...},
  tokens {prompt, completion, total, requests_with_tokens},
  cost_usd,
  latency_ms {avg, p50, p95, p99, histogram{<=50ms,50-100ms,...}},
  budget   ← 由 main.py 附加
  ```
  → KPI 卡：`success_rate`、`latency_ms.p95`、`failure_count/total_requests`、`tokens.total`。
  → 長條圖：`latency_ms.p50/p95/p99` + `failures_by_category`。

---

## 三、設計未提、但 UI 落地必須知嘅風險

### A. Scope-gated 鉴权（唔係純 login）
- `/api/health`(health:read)、`/api/metrics`(metrics:read)、`/api/dashboard`(dashboard:read)、`/api/budget`(budget:read) 用 `_require_scope(...)` Dependency，**唔係單純 logged-in**。
- `/api/events` / `/api/vault` 用 `_auth`（session JWT，dek 解鎖前提）。
- **UI 團隊必須確認**：前端持嘅 session JWT（`localStorage['kr_session_token']`）自帶呢啲 scope；若無，要改攞 service-token 或 backend 發 token 時帶 scope。呢點設計完全冇提，係整合最大盲點。

### B. Origin-guard
- 呢啲 endpoint 受 origin-guard 守（`EXPECTED_ORIGIN=http://127.0.0.1:18317`）。plain browser 跑會 403（已知 Tauri metadata 報錯）；Tauri runtime 或同 Origin 先過。

### C. 「數據為合成」標註要保留
- 原型頂欄標註正確。接 live 後，空狀態只應喺**未開鎖（503）/ 無 scope（403）**時顯，唔係「endpoint 缺失」。

---

## 四、建議修正（畀 UI Designer / 前端）

1. **第 9 節 endpoint 表全改**：`/api/keys`→`/api/vault`；`/api/dashboard.expiring`→`/api/dashboard`(讀 `expiring`)；`/api/events` 由「待補」改為「已存在，即接」。
2. **第 8 節盲點 #1 重寫**：`/api/events` 已存在 → 最近事件面板直接接 live，空狀態只留畀未開鎖。
3. **補 scope 章節**：明列每個 endpoint 所需 scope + 前端點樣攞/帶 token。
4. **KPI/圖表欄位名對齊** `snapshot()` 真·key（`success_rate` 係 0–1 float，UI 要 ×100；`latency_ms.p95` 單位 ms）。
5. **憑證增刪改**：backend 已齊，frontend 只需做表單 + 接 `POST/PUT/DELETE /api/vault/{cid}`。

---

## 五、Live 實測（本 session，server task `804rAA` 起重 + vault 開鎖後）

用 session JWT（`localStorage['kr_session_token']` 同源，`Origin: http://127.0.0.1:18317`）逐條 GET，全數 **200 + 真·JSON**：

| Endpoint | Live 結果 |
|---|---|
| `/api/health` | `proxy_ready=True` `count=1` `scheduler_running=True` → Gateway 三態有真·源 |
| `/api/metrics` | `success_rate=1.0`、`latency_ms={p50:1057, p95:1928, p99:4115}`、`failures_by_category={}` → KPI/圖表 shape 正確 |
| `/api/dashboard` | `total=1` `expiring=0` → Triage expiring 欄位可用 |
| `/api/events?limit=5` | **`events[5]` 真·存在**（設計誤判「缺失」徹底推翻；事件可即接 live） |
| `/api/vault` | `items[1]`，欄位含 `id/name/provider/models/expiry/key_hint/health` 等 → 憑證源確係 `/api/vault` 非 `/api/keys` |
| `/api/budget` | `budgets[0]`（尚無設定，空陣列但 endpoint OK）→ 預算卡可接 |
| `/api/agents` | `{agents:[...]}` |
| `/api/providers/pricing-catalog` | `{models:[...]}` |

**关键結論**：admin session JWT **已滿足** `health:read`/`metrics:read`/`dashboard:read`/`budget:read` 等 scope-gated Dependency（全部 200，非 403）。即 UI 落地只需：持 session JWT 作 Bearer + 正確 `Origin`，唔使另攞 service-token。`/api/events` 同 `/api/vault` 用 `_auth`（session）亦 200。

## 六、核對方法
- 讀 `server/main.py` 全部 `@app.get/post/...` route（行 411–1404），逐條對照設計第 9 節引用。
- 讀 `proxy_metrics()` / `snapshot()`（`server/proxy/metrics.py:116`）、`/api/events` handler、`/api/vault` handler 確認回傳 shape。
- 確認 DB `events` 表存在（vault.db `TABLES`）。
- **Live 實測** server（task `804rAA`）+ vault 開鎖後，用 session JWT 逐條 GET 驗證（見第五節）。

# KeyRelay 產品需求文件（PRD · Full Version）

**版本**：v1.0-full
**狀態**：活文檔（living doc），獨立權威 spec
**最後更新**：2026-09-04
**Owner**：產品負責人（sum）
**Source of truth**：本 PRD 以 `server/` 代碼 + `tests/`（299 passed）+ `docs/milestones/*` overview 為事實來源。任何章節如與代碼衝突，以代碼為準並回報更新本文件。

> 章節號對齊代碼註解：**PRD §3 = Agent Management**、**PRD §4 = Security**；其餘順推。

---

## 1. 產品概述

### 1.1 一句話定位
本地 **API Key 中繼／保險庫**（proxy-based API-key vault）：代理 `/v1/chat/completions` 等 LLM 請求，背後按供應商／模型選 key、做健康探測與 failover，對外只暴露一個 stable proxy endpoint。

### 1.2 解決咗咩痛點
- 明文 key 集中管理，永唔落碟（in-memory DEK vault，restart 要重開鎖）
- Key 輪替、健康探測、跨 key / 跨 provider failover
- 速率隔離、並發安全（50+ 並發驗證過）
- 完整可觀測性：`/api/health` `/api/metrics` `/api/events` `/api/trends` `/api/metrics/history`

### 1.3 非目標（本輪）
- 唔做雲端同步（默認）；如要備份由用家自配 WebDAV（未做）
- 唔做多用戶並發編輯（單 admin + viewer 模式）
- 唔做移動端（桌面 / local proxy）

### 1.4 成功指標（SLA）
- `PROXY_TOTAL_DEADLINE` 預設 60s（＝ `PROXY_TIMEOUT`×2，env `KEYRELAY_PROXY_TOTAL_DEADLINE` 可覆寫），總體超時即返 504
- latency p50/p95/p99 契約（perf_sla marker）
- 全 suite 零回退（pre-push hook 跑 pytest）

### 1.5 術語
| 詞 | 意思 |
|----|------|
| DEK / KEK | Data Encryption Key（memory-only）/ Key Encryption Key（Argon2id wrap DEK） |
| proxy_token | 對外 proxy 認證，只存 SHA-256 hash，constant-time verify |
| service token | M2M 長期憑證（Phase 2E） |
| per-agent token | 每個 agent 專屬 token，配 `X-KeyRelay-Agent` 歸因（§3.5） |
| HealthState | HEALTHY / DEGRADED / RATE_LIMITED / DISABLED / UNKNOWN |
| SelectionPolicy | ROUND_ROBIN / LEAST_FAILURE / COST / ... |

---

## 2. 用戶角色與使用者故事

### 2.1 Personas
| 角色 | 權限 | 說明 |
|------|------|------|
| admin | 全權 | 開鎖 / 憑證 CRUD / 多用戶 / scope-gated read endpoint |
| viewer | 只 own keys | 睇自己 key 統計，防全局資料外洩（DASHBOARD_DESIGN_SPEC #7） |
| agent / M2M | service token + per-agent token | `X-KeyRelay-Agent` 歸因 |
| IDE / 外部 client | proxy_token Bearer | Codex / Claude / OpenCode 經 `/v1/chat/completions`，接受 `Authorization: Bearer` 或 `x-api-key` |

### 2.2 使用者故事
- **作為 admin**，我想開鎖 vault 後代理 LLM 請求，令明文 key 唔會散落喺多個 client config。
- **作為 admin**，我想某條 key 429 時自動換下一條 healthy key，唔使手動介入。
- **作為 admin**，我想 dashboard 睇到真實成功率 / 延遲 / 失敗分類，唔係模擬數值。
- **作為 admin**，我想每個 agent 有獨立 token 同歸因，分清邊個 agent 食咗 quota。
- **作為 viewer**，我想只睇到自己 key 嘅統計，唔會睇到其他人嘅全域數據。
- **作為 IDE user**，我想設 `ANTHROPIC_BASE_URL=http://127.0.0.1:18317/v1` 就直接用，遇 429/timeout 行為可預期。

---

## 3. 功能需求

### 3.1 憑證保險庫（Vault）
| Endpoint | 用途 |
|----------|------|
| `POST /api/login` | 開鎖（username+password → session JWT）；DEK 入 memory |
| `POST /api/lock` | 鎖定，清走 `UNLOCKED["dek"]`，proxy 轉 503 |
| `GET /api/vault` | 憑證列表（**唔係** `/api/keys`，secret 唔落回應） |
| `POST/PUT/PATCH/DELETE /api/vault/{cid}` | 憑證 CRUD（需 session JWT `_auth` + CSRF） |
| `POST /api/vault/validate` | 兩步驗證（Phase：新增 validate endpoint） |

- DEK 只存 memory；restart 無 key → proxy 返 503 直到重開鎖
- secret 用 DEK encrypt 落 DB；JWT 只認身份，唔解密
- proxy token：`gen_proxy_token`（32B CSPRNG + SHA-256 hash，plaintext 只顯一次）

### 3.2 代理路由（Proxy）
| Endpoint | 用途 |
|----------|------|
| `POST /v1/chat/completions` | OpenAI-compatible proxy（stream → SSE pass-through） |
| `POST /v1/messages` | Anthropic proxy |
| `GET /v1/models` | 動態聚合所有 healthy key 嘅 model（via Router） |

- `proxy_guard` 順序：loopback Origin → auth 401 → state 503 → route
- 接受 `Authorization: Bearer <proxy_token>` 或 `x-api-key`（同一 token，constant-time verify）
- `PROXY_TOTAL_DEADLINE` 總體超時即返 504（根治 30s×3 級聯 hang）

### 3.3 智能路由 Smart Router（Phase 2A）
- 模型 alias 解析（gpt-4→gpt-4o，雙向 match）、`model=auto` 預設選模
- 跨 provider 同能力 fallback、成本優先排序、`/v1/models` 動態聚合
- `Router.select_model_and_key()` 接線 engine.handle（chat + stream）；無 router 時落 legacy branch
- 詳見 `docs/milestones/Phase2A-overview.md`

### 3.4 Key Selection + Health + Failover
- ≥4 選擇策略（ROUND_ROBIN / LEAST_FAILURE / COST / ...），concurrency-safe（`asyncio.Lock`）
- HealthState enum 5 態 + cooldown（cooldown 中 key 唔被後續 request 揀到）
- FailureClassifier：`auth_error` / `rate_limit` / `transport` / `unknown`
- RetryController：per-request budget、cross-key isolation（invariant #2：Key state ≠ Request retry state）

### 3.5 Agent Management（PRD §3 1.8 IDE 連接狀態）
| Endpoint | 用途 |
|----------|------|
| `GET/POST /api/agents` | agent 列表 / 手動新增 |
| `GET/PATCH/DELETE /api/agents/{aid}` | agent 詳情 / 改 / 刪 |
| `GET /api/agents/{aid}/status` | 連接狀態（connected/degraded/error/offline/pending） |
| `GET /api/agents/scan` · `/scan-status` | 自動掃描（Phase 2 排程 loop） |
| `POST /api/agents/{aid}/token` · `DELETE .../token` | per-agent token create/revoke |
| `GET /api/agents/{aid}/token/status` | token 狀態 |
| `GET /api/agents/{aid}/model-list` | 發現嘅 model 列表 |
| `GET /api/agents/health-overview` | Agent 連接全景 |

- **per-agent token 已落手**（backend）；`X-KeyRelay-Agent` header 喺 engine 轉發點 inject 歸因
- 模型發現：Phase 2.5 best-effort `GET {base}/v1/models`，持久化 discovered_models

### 3.6 Observability
| Endpoint | 用途 |
|----------|------|
| `GET /api/health` | `proxy_ready` + per-key health（Gateway 三態來源） |
| `GET /api/metrics` | 成功率 / latency p50-p95-p99 / 失敗分類 / per-key·per-provider / tokens |
| `GET /api/events` | 事件時間線（metadata-only ring buffer：ts/key_id/type/provider/message_hash） |
| `GET /api/trends` | 趨勢（in-memory，server lock 後冇） |
| `GET /api/metrics/history` | 持久化 metrics_snapshots（Phase 3.2） |
| `GET /api/dashboard` | `total` + `expiring(30d)`（Triage 來源） |

- Dashboard（C3）：`static/index.html` 消費 `/api/health` + `/api/metrics`
- 結構化 activity log / metrics **絕不記** secret / prompt / response / content
- streaming 設 tokens=None（計數低估，UI 標註「僅非串流」）

### 3.7 成本與定價
- `router.pricing_for` / `estimate_cost` / per-cred override（`set_cred_pricing` / `pricing_for_cred`）
- `GET /api/price-compare`：輸入 tokens → est_cost，按成本升序（Phase 3.1）
- `GET /api/budget` + `POST /api/budget`：預算設定（Phase 2C）
- `GET /api/balances` + `GET /api/balances/by-key/{key_id}`：per-key model quota（Phase 2F）

### 3.8 自動化
| Endpoint | 用途 |
|----------|------|
| `GET/POST /api/webhooks` · `/{wid}` CRUD | 通知 webhook（Phase 6） |
| Phase 5 自動簽到 | heartbeat / health monitoring + dashboard UI |

---

## 4. 數據模型（SQLite，`data/vault.db`）

| 表 | 用途 | 關鍵欄 |
|----|------|--------|
| `credentials` | 憑證（secret 用 DEK encrypt） | id, name, provider, models, priority, health_state, encrypted_secret |
| `events` | metadata-only 時間序（審計） | id, ts, event, key_id, provider, model, status, category, agent_id |
| `agents` | agent 註冊 + 狀態（PRD §3 1.8） | id, name, type, api_base_url, credential_id, status, last_seen |
| `metrics_snapshots` | 持久化指標（Phase 3.2） | bucket(hourly/daily), ts, total_requests, success/failure, tokens, cost_usd, latency_*, by_key_json, by_provider_json |
| `webhooks` | 通知端點（Phase 6） | id, url, threshold, scope |
| `balances`（per-cred quota） | per-key model quota（Phase 2F） | credential_id, model, limit_usd, remaining |

> schema migration 用 `_add_col()` idempotent，唔使手寫 ALTER TABLE。

---

## 5. 安全模型（PRD §4）

### 5.1 Origin 嚴檢（DNS rebinding 防線）
所有 `/api` 必須嚟自 `http://127.0.0.1:PORT`，否則 403；前端必帶正確 `Origin`。

### 5.2 認證分層
- admin session JWT（scope-gated read endpoint）
- proxy_token（constant-time verify，只存 hash）
- service token（M2M 長期憑證，Phase 2E）
- per-agent token（§3.5）
- `proxy_guard` 豁免：`_PREAUTH_PATHS` + valid service token + valid human JWT

### 5.3 密鑰保護
- DEK 只存 memory，lock 即清走；secret 用 DEK decrypt
- activity log / metrics 絕不記 secret / prompt / response / content
- Config Generator reveal-once，token 唔入 DOM

### 5.4 傳輸安全
- 所有上游 httpx client `verify=True, trust_env=False`（防 MITM + 防機上 proxy 攔截）
- CSP header middleware（SECURITY.md T3）、TLS verify config

### 5.5 威脅模型
- 詳見 `SECURITY.md`；origin-guard + vault DEK memory-only + proxy token constant-time 三層紅線

---

## 6. 非功能需求
- **性能**：total deadline 60s（兩次 full attempt）；p95 契約；streaming tokens=None（UI 標註）
- **可用性**：always-on；restart 重開鎖；vault 鎖即 503
- **併發**：50+ 並發驗證過（`test_concurrency.py`）
- **可觀測性**：完整 API 契約露出
- **可測試**：pre-push hook（ECC）跑 pytest，test 唔可以掛才 push

---

## 7. 架構不變量（Invariants）
1. **UI Session ≠ Proxy Token**
2. **Key state ≠ Request retry state**
3. **Provider adapter ≠ KeyRelay logic**（adapter 只做 protocol 轉換）
4. **Router ≠ KeyPool.select() ≠ RetryController**（三權分離）

---

## 8. 里程碑歷程（as-built，已驗收）

| Milestone | 狀態 | 核心 acceptance |
|-----------|------|-----------------|
| **A · Proxy Skeleton** | ✅ 2026-08-12 | `/v1` 通；token 只存 hash；401 先於 503；PROXY_READY 不變式；15 tests |
| **B1 · Key Selection** | ✅ | ≥4 策略、concurrency-safe |
| **B2 · Failure/Retry** | ✅ | FailureClassifier + RetryController per-request budget |
| **B3 · Health/Cooldown** | ✅ | HealthState 5 態 + cooldown；`/api/health` |
| **B4 · Concurrency** | ✅ | 50 並發過 |
| **B5 · Observability** | ✅ | 結構化 activity log（security-safe） |
| **B6 · Config Generator** | ✅ | reveal-once token 唔入 DOM |
| **B-Exit Gate** | ✅ 72 PASS / E2E 5 | Claude Code→/v1→Anthropic 全鏈；真 key 腳本待用家 |
| **C1 · Metrics** | ✅ 2026-08-13 | `/api/metrics` 9 必填 key；8 tests |
| **C2 · Google/Custom adapter** | ✅ 2026-08-13 | `GoogleAdapter`+`CustomAdapter`；contract 6→8 |
| **C3 · Dashboard UI** | ✅ 2026-08-13 | dashboard 消費 health+metrics；6 測試 |
| **Phase 2A · Smart Router** | ✅ | `router.py` + 接線；16 router / 299 suite |
| **Phase 2E · Service Token** | ✅ | M2M；176 PASS |
| **Phase 2F · 帳戶餘額面板** | ✅ | per-key model quota |
| **Phase 3.1 · 價格比較** | ✅ | `/api/price-compare` |
| **Phase 3.2 · Metrics history** | ✅ | `metrics_snapshots` + `/api/metrics/history` |
| **Phase 4 / 5 / 6** | ✅ | 通知 webhook + 自動簽到；git HEAD 已含 |

> 全 suite：**299 PASS**。詳見各 `docs/milestones/*-overview.md`。

---

## 9. 路線圖（未來，已校正）

> ⚠️ 市場/競品文（`deliverables/product-strategy/*`，2026-09-04）將大量**已 ship** 功能寫成「未來」，且 Phase 編號同實際唔同，**唔可作工程排期**。以下係對返真 code 後嘅真·backlog：

### 9.1 真正未完成（priority 排序）
| 優先級 | 項目 | 狀態 | 說明 |
|--------|------|------|------|
| P0 | 預算 gauge 前端 | 後端 ready，UI 缺 | `/api/budget` 有；DASHBOARD_DESIGN_SPEC #9 列未做 |
| P0 | 價格比較前端頁 | 後端 ready，UI 缺 | `/api/price-compare` 有（Phase 3.1），頁未做 |
| P1 | Agent 管理前端視圖 | 後端 ready，UI 缺 | per-agent token/scan/health-overview 齊，dashboard 視圖未完整 |
| P2 | WebDAV 加密備份 | 未做 | 用家自配，非默認 |
| P2 | Agent 自動掃描排程成熟度 | 部分 | Phase 2 排程，可強化 |

### 9.2 建議節奏
1. 先補 P0 前端缺口（後端都 ready，風險低、即刻有用）
2. 再做 P1 Agent 管理視圖，強化「AI 工具箱」中樞定位
3. P2 視需求決定（WebDAV 備份係真市場缺口）

---

## Appendix A. 市場與競品參考（來自 `deliverables/product-strategy/`，已過期警示）

> 以下三份文由「產品戰略 AI 團隊」生成（2026-09-04），**經對返真 code 驗證後確認嚴重過期**：佢哋將 `/api/events`、metrics history、balances、price-compare、webhooks、自動簽到、per-agent token 等已 ship 功能寫成「未來 / 计划中」。只可作市場定位 / 競品視角參考，唔可作工程排期。

- `prd-keyrelay-features-2026-09-04.md`：功能规格书（TL;DR / 结论卡片 / 行动清单 / Non-goals）
- `competitive-analysis-keyrelay-2026-09-04.md`：竞品分析（功能矩阵 / USP / 市场缺口 / 威胁 / 行动建议）— KeyRelay vs all-api-hub vs quotio
- `roadmap-keyrelay-2026q4-2026-09-04.md`：路线图（Q4 2026 / Q1 2027 / Q2 2027）— 命名碰撞，其 Phase 1-3 ≠ 本 PRD Phase 編號

### A.1 狀態校正表（claim → 真實 code）
| 策略文聲稱（future） | 真實 | 證據 |
|----------------------|------|------|
| metrics history | ✅ ship | Phase 3.2 `metrics_snapshots` + `/api/metrics/history` |
| `/api/events` | ✅ ship | `server/main.py` GET /api/events |
| 预算 gauge 前端 | ❌ 缺 | DASHBOARD_DESIGN_SPEC #9 |
| per-key model 余额 | ✅ ship | Phase 2F `/api/balances/by-key` |
| 价格比较前端 | ❌ 缺 | `/api/price-compare` 後端有，UI 未做 |
| per-agent token | ✅ ship | `/api/agents/{aid}/token`+`/token/status` |
| health-overview | ✅ ship | `/api/agents/health-overview` |
| webhook 通知 | ✅ ship | Phase 6 `/api/webhooks` |
| 自動簽到 | ✅ ship | Phase 5 |

### A.2 仍可採用嘅市場洞察
- **USP**：安全可信（對返真·code 先）/ 本地-first 唔上雲 / 精細路由 / 完整 API 契約露出
- **市場缺口（真）**：跨-agent 連接可視化前端、WebDAV 備份、預算/價格前端
- **威脅**：all-api-hub（跨平台）、quotio（原生體驗）、新進者（OpenRouter/vLLM UI）

---

## Appendix B. 開放問題 / 待拍板
- per-agent token 前端管理 UI 範圍（backend 已 ready）
- WebDAV 備份是否做（默認關，用家自配）
- 三份策略文是否標記「已過期」或歸檔（建議：降級為市場參考）
- viewer 角色資料縮範圍（DASHBOARD_DESIGN_SPEC #7）前端是否已落實

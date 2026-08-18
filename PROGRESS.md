# KeyRelay 整體開發進度（PROGRESS）

## ⏱ 最後更新：2026-08-18
- 基準：PRD-API-Dashboard.md（workspace 根目錄）
- 證據：實際 code / git，非 summary
- HEAD：`ed06f52`（fix: repair price-compare card HTML + renderPriceCompare null-safety）
- Tests：**265 passed**（+2 孤立 monkeypatch 環境特異，隔離 run 均 pass）
- 當前位置：**Phase 1a / 1b / 2 / 2E / 2.5 / 3.1 / 3.2 全完成；Phase 4 安全加固（TLS verify + CSP header + KeyPool architectural）已落地並推送**

圖例：✅ 完成 ｜ 🟡 部分（有基礎未完整）｜ ❌ 未做 ｜ 📋 只係計劃（design doc，未寫 code）

---

## 1. PRD 階段進度

### Phase 1a — Walking Skeleton
| 項 | 狀態 | 證據 |
|---|---|---|
| Vault 加密存 key | ✅ | `credentials` 表 `enc_secret`+信封加密 (db.py:31-45)；KEK/DEK 於 vault_meta |
| 到期追蹤 | ✅ | `credentials.expiry` (db.py:39)；`/api/dashboard` 返 `expiring` 計數 |
| 搜尋 | ✅ | `/api/search` (main.py:910) — 補返舊 PROGRESS 標 ❌ 嘅漏項 |
| 簡單儀表板 | ✅ | `static/index.html` + `app.js` + `styles.css`（`static/dashboard.html` 已改名 index.html，commit d42378b） |
| 解鎖頁 | ✅ | `/api/login` `/lock` `/me`；`EXPECTED_ORIGIN` guard (config.py) |
| 備份 / recovery | ✅ | `/api/backup` GET/POST；`/api/recovery/status` `/reset`；recovery_key 一次顯示 (db.py) |

### Phase 1b — 用量 / 健康 / 代理輪流 / failover
| 項 | 狀態 | 證據 |
|---|---|---|
| 用量追蹤 | ✅ | `/api/metrics` `/budget`；`proxy/metrics.py` `proxy/budget.py` |
| 有效性測（key 健康） | ✅ | `/api/health` 返 `proxy_ready` + 每 key 健康 |
| 代理多 key 輪流 | ✅ | `keypool.SelectionPolicy`：ROUND_ROBIN / FAILOVER / WEIGHTED / LEAST_FAILURE / FILL / COST（6 種）；`router.select_model_and_key()` 按 `router.policy` 真正下發（舊 SelectionPolicy 係 dead code，本輪接駁） |
| failover | ✅ | `engine.py` B2 retry/failover；`provider.py` 狀態分類 |
| **IDE 連接狀態（代理管理）** | ✅ | `agents` 表 + CRUD + `/api/agents/scan` (main.py:796) + per-agent token rotate/revoke/status + UI 狀態燈（舊 PROGRESS 標 ❌，已落地） |

### Phase 2
| 項 | 狀態 | 證據 |
|---|---|---|
| 路由策略（load balance / 填滿優先） | ✅ | `db.meta_get/set("selection_policy")` 持久化 + `GET/PATCH /api/settings` + Dashboard `#view-settings` 下拉（6 選項）；`engine.set_selection_policy()` 即時套用 + `EFFECTIVE_POLICY` 全局；`router.policy` 真正控制 `select_model_and_key()` |
| Fallback 模型（virtual→real） | ✅ | virtual→real alias 解析（gpt-4→gpt-4o 同 provider，resolved_from 供 observability）；cross-provider fallback ✅；test_model_alias_fallback ×7 |
| 趨勢圖 | ✅ | `/api/trends` + `db.get_trends()` 讀 `events` 表按 provider 時間分桶（test_trends_export.py） |
| 匯出 | ✅ | `/api/export` 支援 events / metrics CSV（test_trends_export.py）；**live mode export 掣原本係 raw `<a>` 漏 auth header 會 403** → 改做 `data-export` 掣 + `downloadExport()` 帶 `SESSION_TOKEN` fetch + blob 落檔（commit 見 §3） |
| 自動掃描（Phase 2.5） | ✅ | 後台 `_agent_scan_loop()`（config.AGENT_SCAN_INTERVAL 預設 60s）週期探活；`run_agent_scan_once()` 探活→`/v1/models` 發現→寫 `agents.discovered_models`/`status`/`last_seen`；`/api/health` 加 `last_agent_scan`/`agent_scanner_running`；Dashboard 代理表加「發現模型」欄 |
| 健康檢查（排程） | ✅ | FastAPI lifespan 起 30s loop → `keypool.probe_all()` 主動探活（trust_env=False 共用 client）；`/api/health` 加 `last_scheduled_check`/`scheduler_running` |

### Phase 2E — M2M / Service Token + Webhook（本輪新增）
| 項 | 狀態 | 證據 |
|---|---|---|
| Service Token（M2M 長期憑證，豁免 15min 閒置自鎖） | ✅ | `service_tokens` 表 + 7 routes (main.py:376-431)；scope 限制；`origin_guard` 豁免合法 service token |
| Dashboard 服務憑證卡（發卡/列出/撤銷/刪除/只顯一次） | ✅ | `static/index.html` `#view-service-tokens` + `loadServiceTokens()` + `#token-modal` 複用 |
| Webhook subscriber 管理（admin CRUD，URL 校驗 http(s)） | ✅ | 5 routes (main.py:472-509) + `webhook_subscribers` 表 (db.py:131) |
| Webhook send（scope `webhook:send`，SSRF 安全，HMAC-SHA256 簽章，審計） | ✅ | `POST /api/webhook/send` (main.py:516) + `_deliver_webhook`；只去已註冊 subscriber |
| Webhook receive（scope `webhook:receive`，入站審計，202） | ✅ | `POST /api/webhook/receive` (main.py:528) |
| SCOPES 白名單含 `webhook:send`/`webhook:receive` | ✅ | db.py:844-845；`INTEGRATION_SCOPES["workbuddy"]` 捆綁（無 `users:read`/`budget:read`） |

### Phase 3
| 項 | 狀態 | 證據 |
|---|---|---|
| 比價 | ✅ | `GET /api/price-compare?prompt_tokens=&completion_tokens=`（metrics:read）；按 est_cost ASC 排序；返回 `{models, cheapest, fastest}`；`static/index.html` 渲染 top-15 表格（`renderPriceCompare()`）；`tests/test_price_compare.py` 16 tests |
| 擷取擴展 | ✅ | `metrics_snapshots` 表（hourly/daily bucket）+ `write_snapshot`/`prune_snapshots`/`get_metrics_history`（db.py）+ `_metric_snapshot_loop()` 排程（每小時，config.METRIC_SNAPSHOT_INTERVAL=3600s）+ `POST /api/metrics/snapshot` + `GET /api/metrics/history`（metrics:write/metrics:read）+ `tests/test_metrics_history.py` 4 tests + `tests/test_metrics_history_api.py` 6 tests |
| 自動簽到 | ❌ | — |

### Phase 4 — 安全加固
| 項 | 狀態 | 證據 |
|---|---|---|
| Upstream TLS verification（T7） | ✅ | `config.VERIFY_UPSTREAM_TLS`（env `KEYRELAY_VERIFY_UPSTREAM_TLS`）；wired 至 `engine.make_client()`、`provider.health_check()`、`discovery._probe_openai/_probe_anthropic()`、`_deliver_webhook`；`tests/test_upstream_tls_verify.py` 6 tests + `tests/test_security_tls_verify.py` 3 tests |
| Content-Security-Policy header（T3） | ✅ | `server/main.py` `csp_header_middleware`（HTTP middleware）；所有 `/api/*` 回應加 `Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' https://127.0.0.1:18317; frame-ancestors 'none';`；`tests/test_csp_header.py` 2 tests |
| KeyPool architectural invariant test | ✅ | `tests/test_keypool.py` 9 tests covering key state transitions, probe_all, derived HealthState + cooldown snapshot |
| SECURITY.md 文檔 | ✅ | 建立 T7 TLS + T3 CSP 契約 |

---

## 2. 超出 PRD 已做
- **多用戶 JWT RBAC** — `users` 表 + roles；`/api/users` CRUD
- **Token revoke + jti 黑名單** — `jwt.py`；`/api/auth/revoke` `/api/auth/revoke-all`
- **Streaming cost 追蹤** — `provider.py` `stream_options.include_usage=True`
- **真·E2E 腳本** — `scripts/real_e2e.py`
- **搜尋 `/api/search`** — 補返 Phase 1a 漏項 (main.py:910)
- **M2M Service Token + Webhook（Phase 2E）** — 見上節
- **Dashboard 高保真原型** — `static/index.html`（`USE_DEMO=true` 原型 + live `api()` 接線；APP_VERSION 1.5.0）
- **per-key priority/weight 編輯 UI** — 憑證庫表格即時改優先級/權重（見 §1b 代理多 key 輪流 + §4 已結項）

---

## 3. Git / 測試
- HEAD = `ed06f52`（fix: repair price-compare card HTML + renderPriceCompare null-safety）
- **265 tests passed**（`pytest`，受控 env `/Users/sum/.workbuddy/binaries/python/envs/default/bin/python`；+2 孤立 monkeypatch 環境特異 failure，隔離 run 均 pass）
- 最近 commits（節選）：
  - `ed06f52` fix(ui): repair price-compare card HTML + renderPriceCompare null-safety
  - `72b6023` feat: CSP header middleware (SECURITY.md T3)
  - `157e6ba` feat: TLS verify config + PATCH discover wiring + webhook fix
  - `7478610` Phase 3.1: Price Compare endpoint + UI panel（JS template literal 修正）
  - `884f77c` docs(phase3-breakdown): 比價 + 擷取擴展 拆解
  - `a62f2c8` feat(Phase 2.5-ext): per-cred endpoint discovery + NIM pricing
  - `2d12bc7` fix(origin-guard): 豁免合法人類 JWT（根治 live 匯出 403）
  - `8f0c1a1` docs(PROGRESS): 全面重寫 + Phase 2E 已結項
  - `76de210` fix: live mode export 掣改 authenticated fetch（避 403）
  - `45e6d5d` feat: model-level (virtual→real) fallback — alias 解析同 provider
  - `8dd794f` feat: per-key priority/weight 編輯 UI（憑證庫即時改 + PATCH endpoint）
  - `3758f15` feat: 路由策略全套+持久化+UI / 自動掃描擴展（Phase 2.5）
  - `a49ddc8` feat: 30s 排程健康檢查（Phase 2）
  - `77094fb` Phase 2E: Webhook 端點 + Dashboard Service Token 卡 + PROGRESS 重寫
  - `8589338` Phase 2E: Service Token
  - `3fece82` fix: 修復「所有掣冇反應」
  - `9ce2f41` fix: 加頂層 error boundary + loading 指示器
  - `d42378b` test: dashboard→index 改名更新斷言
  - `f0ec308` revoke + streaming cost + real E2E
  - `d761cc8` Phase 2（fallback / cost-budget / RBAC / jti）
  - `5ea3053` Initial commit

### 工作樹狀態
- ✅ 乾淨（本輪）：Phase 3.1 價格比較 endpoint + UI panel + 11 tests 已 commit + push；JS template literal `${expr</tag>` 模式全面修正（renderPriceCompare + catch-block + empty-row + placeholder）。HEAD = `7478610`，origin/main 已同步，ahead/behind `0/0`。
- ⚠️ `.omo/` 已加 `.gitignore`；`.codegraph` symlink 指向 `.omo/`，經 `.git/info/exclude` 忽略，同樣唔入庫。

---

## 4. 已知 gap / 阻礙
1. **server 跨 turn 被環境 kill** → live 驗收要同 turn 做 / 開頭先重起（唔影響 code，影響 demo）。
2. ~~**model-level fallback** 未確認（cross-provider fallback ✅）~~ → ✅ 已落地（virtual→real alias 解析，commit `45e6d5d`；跨 provider fallback 早已 ✅）。
3. ~~**live 匯出 metrics CSV 403（origin 唔啱）**~~ → ✅ 已根治（commit `2d12bc7` + `33acab9`）。**真正根因（二次修補）**：`USE_DEMO=true` 令 dashboard 永久行 DEMO 假數據、唔使 login；而 `origin_guard` 連 `/api/login` `/api/status` 都硬檢 foreign origin → preview proxy 開 dashboard 根本登入唔到，`SESSION_TOKEN` 永遠 null，export 個 request 冇 JWT → 403。上次 `2d12bc7` 只豁免「已有 valid JWT」，但 you can't get a JWT if login 都過唔到。`33acab9` 改為對預認證 bootstrap（`/api/login` `/api/setup` `/api/status` `/api/recovery/reset`）跳過 origin 檢查（安全：呢啲端點要密碼/recovery key，DNS rebinding 對跨站攻擊者無用；資料端點仍要 valid JWT）。前端同步 `USE_DEMO=false`（live 模式）+ `downloadExport` 加「請先登入再匯出」守衛。

---

## 5. 下一步（用戶排嘅順序）
**Vault → 用量追蹤 → 代理管理 → 擴展 → M2M/Webhook → 趨勢圖/匯出/30s 健康檢查 → 路由 UI / 自動掃描擴展（done）**
- 已完成：Vault ✅ 用量 ✅ 代理管理（agents）✅ M2M Service Token ✅ Webhook ✅ 趨勢圖 ✅ 匯出 ✅ per-agent 歸因 ✅ 30s 排程健康檢查 ✅ 路由策略 UI ✅ 自動掃描擴展 ✅ per-key priority·weight 編輯 ✅
- 用戶列嘅 4 項（趨勢圖 / export / 30s / per-agent）：3 項（趨勢圖 / export / per-agent）對返真 code 發現早已實做 + 有 test；得 **30s 排程健康檢查** 係真缺口，本輪補完（commit `a49ddc8`）。
- 下一步建議：
  1. 路由策略 UI 設定 / 「填滿優先」 / 自動掃描擴展（Phase 2.5）→ ✅ 本輪完成（commit 見 §3）。
  2. Phase 3 比價 / 擷取擴展 → 用戶確認本輪唔做（AskUserQuestion q-1 答「本輪唔做」）。
  3. model-level fallback 確認 ✅（virtual→real alias 解析已落地，commit `45e6d5d`，見 §2 / §4）。

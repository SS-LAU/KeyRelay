# KeyRelay 整體開發進度（PROGRESS）

> 最後更新：2026-08-17 ｜ 基準：PRD-API-Dashboard.md（workspace 根目錄）｜ 證據來自實際 code / git，非 summary
> 當前位置：**Phase 1a / 1b 全完成；Phase 2E（M2M Service Token + Webhook）全完成；Phase 2 趨勢圖 / 匯出 / 30s 排程健康檢查 全完成；剩路由 UI / 自動掃描擴展；Phase 3 未開**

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
| 代理多 key 輪流 | ✅ | `keypool.SelectionPolicy`：ROUND_ROBIN / FAILOVER / WEIGHTED / LEAST_FAILURE；`router.py` |
| failover | ✅ | `engine.py` B2 retry/failover；`provider.py` 狀態分類 |
| **IDE 連接狀態（代理管理）** | ✅ | `agents` 表 + CRUD + `/api/agents/scan` (main.py:796) + per-agent token rotate/revoke/status + UI 狀態燈（舊 PROGRESS 標 ❌，已落地） |

### Phase 2
| 項 | 狀態 | 證據 |
|---|---|---|
| 路由策略（load balance / 填滿優先） | 🟡 | keypool 已有 ROUND_ROBIN/WEIGHTED/LEAST_FAILURE；無 UI 設定 + 無「填滿優先」專項 |
| Fallback 模型（virtual→real） | 🟡 | cross-provider fallback ✅；model-level fallback 未確認 |
| 趨勢圖 | ✅ | `/api/trends` + `db.get_trends()` 讀 `events` 表按 provider 時間分桶（test_trends_export.py） |
| 匯出 | ✅ | `/api/export` 支援 events / metrics CSV（test_trends_export.py） |
| 自動掃描 | 🟡 | `/api/agents/scan` 基礎已做；自動發現 provider / 批量擴展留 Phase 2.5 |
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
| 比價 | ❌ | — |
| 擷取擴展 | ❌ | PRD §5 非目標 |
| 自動簽到 | ❌ | — |

---

## 2. 超出 PRD 已做
- **多用戶 JWT RBAC** — `users` 表 + roles；`/api/users` CRUD
- **Token revoke + jti 黑名單** — `jwt.py`；`/api/auth/revoke` `/api/auth/revoke-all`
- **Streaming cost 追蹤** — `provider.py` `stream_options.include_usage=True`
- **真·E2E 腳本** — `scripts/real_e2e.py`
- **搜尋 `/api/search`** — 補返 Phase 1a 漏項 (main.py:910)
- **M2M Service Token + Webhook（Phase 2E）** — 見上節
- **Dashboard 高保真原型** — `static/index.html`（`USE_DEMO=true` 原型 + live `api()` 接線；APP_VERSION 1.5.0）

---

## 3. Git / 測試
- HEAD = `a49ddc8`「feat: 30s 排程健康檢查（Phase 2）」，已 push `origin/main`
- **193 tests passed**（`pytest`，受控 env `/Users/sum/.workbuddy/binaries/python/envs/default/bin/python`）
- 最近 commits（節選）：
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
- ✅ 乾淨：本輪全部改動（30s 排程健康檢查 + `.omo/` gitignore）已 commit + push。
- ⚠️ `.omo/` 已加 `.gitignore`（外部 run-continuation 工具緩存，唔入版本庫）。

---

## 4. 已知 gap / 阻礙
1. **server 跨 turn 被環境 kill** → live 驗收要同 turn 做 / 開頭先重起（唔影響 code，影響 demo）。
2. **Phase 2 自動掃描** 只做到 `/api/agents/scan` 基礎，擴展（自動發現 provider / 批量）留 Phase 2.5。
3. **路由策略 UI 設定 + 「填滿優先」** 未做（keypool 已有 ROUND_ROBIN/WEIGHTED/LEAST_FAILURE，但無 UI + 無 dedicated fill-priority）。
4. **model-level fallback** 未確認（cross-provider fallback ✅）。

---

## 5. 下一步（用戶排嘅順序）
**Vault → 用量追蹤 → 代理管理 → 擴展 → M2M/Webhook → 趨勢圖/匯出/30s 健康檢查（done）→ 路由 UI / 自動掃描擴展**
- 已完成：Vault ✅ 用量 ✅ 代理管理（agents）✅ M2M Service Token ✅ Webhook ✅ 趨勢圖 ✅ 匯出 ✅ per-agent 歸因 ✅ 30s 排程健康檢查 ✅
- 用戶列嘅 4 項（趨勢圖 / export / 30s / per-agent）：3 項（趨勢圖 / export / per-agent）對返真 code 發現早已實做 + 有 test；得 **30s 排程健康檢查** 係真缺口，本輪補完（commit `a49ddc8`）。
- 下一步建議：
  1. Phase 2 剩項：路由策略 UI 設定 / 「填滿優先」、自動掃描擴展（Phase 2.5）
  2. Phase 3 比價 / 擷取擴展（非目標可選）

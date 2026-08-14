# KeyRelay 整體開發進度（PROGRESS）

> 最後更新：2026-08-14 ｜ 基準：PRD-API-Dashboard.md（workspace 根目錄）｜ 證據來自實際 code / git，非 summary
> 當前位置：**Phase 1b 大致完成，唯一重大 gap = PRD 1.8 IDE 連接狀態（即「代理管理」模塊）**

圖例：✅ 完成 ｜ 🟡 部分（有基礎未完整）｜ ❌ 未做 ｜ 📋 只係計劃（design doc，未寫 code）

---

## 1. PRD 階段進度

### Phase 1a — Walking Skeleton
| 項 | 狀態 | 證據 |
|---|---|---|
| Vault 加密存 key | ✅ | `credentials` 表 `enc_secret`+信封加密 (db.py:31-45)；KEK/DEK 於 vault_meta |
| 到期追蹤 | ✅ | `credentials.expiry` (db.py:39)；`/api/dashboard` 返 `expiring` 計數 |
| 搜尋 | ❌ | 全 repo grep `search/q/query` = 0 命中，無搜尋 endpoint |
| 簡單儀表板 | ✅ | `/api/dashboard` `/health` `/metrics` `/budget`；`static/index.html` + `static/dashboard.html` |
| 解鎖頁 | ✅ | `/api/login` `/lock` `/me`；`EXPECTED_ORIGIN` guard (config.py:13) |
| 備份 / recovery | ✅ | `/api/backup` GET/POST；`/api/recovery/status` `/reset`；recovery_key 一次顯示 (db.py:144-166) |

### Phase 1b — 用量 / 健康 / 代理輪流 / failover
| 項 | 狀態 | 證據 |
|---|---|---|
| 用量追蹤 | ✅ | `/api/metrics` `/budget`；`proxy/metrics.py` `proxy/budget.py` |
| 有效性測（key 健康） | ✅ | `/api/health` 返 `proxy_ready` + 每 key 健康 |
| 代理多 key 輪流 | ✅ | `keypool.SelectionPolicy`：ROUND_ROBIN / FAILOVER / WEIGHTED / LEAST_FAILURE (keypool.py:46-192)；`router.py` |
| failover | ✅ | `engine.py` B2 retry/failover；`provider.py` 狀態分類 SUCCESS/COOLDOWN/NO_FAILOVER (L43-46) |
| **IDE 連接狀態** | ❌ | **0 backend，得 `AGENT_MANAGEMENT_DESIGN.md` 計劃**（對齊 PRD 1.8，最大 gap） |

### Phase 2
| 項 | 狀態 | 證據 |
|---|---|---|
| 路由策略（load balance / 填滿優先） | 🟡 | keypool 已有 ROUND_ROBIN/WEIGHTED/LEAST_FAILURE；但無 UI 設定 + 無「填滿優先」專項 |
| Fallback 模型（virtual→real） | 🟡 | cross-provider fallback ✅（`test_cross_provider_fallback.py`）；model-level fallback 未確認 |
| 趨勢圖 | ❌ | 無時間序 endpoint（`/api/metrics` 只計數） |
| 匯出 | ❌ | 無 `/api/export` |
| 自動掃描 | 📋 | 放 Phase 2.5（PRD）；計劃見 `AGENT_MANAGEMENT_DESIGN.md` |
| 健康檢查（排程） | 🟡 | `/api/health` 有；但「每 30s 排程探活」未實作（靠 dashboard 拉） |

### Phase 3
| 項 | 狀態 | 證據 |
|---|---|---|
| 比價 | ❌ | — |
| 擷取擴展 | ❌ | Phase 3.3 可選；PRD §5 非目標 ❌ 全功能擴展 |
| 自動簽到 | ❌ | — |

---

## 2. 超出 PRD 已做
- **多用戶 JWT RBAC** — `users` 表 + roles；`/api/users` CRUD
- **Token revoke + jti 黑名單** — `jwt.py:57,75-83`；`/api/auth/revoke` `/api/auth/revoke-all`
- **Streaming cost 追蹤** — `provider.py:197` `stream_options.include_usage=True`
- **真·E2E 腳本** — `scripts/real_e2e.py`（commit f0ec308）
- **Dashboard 高保真原型** — `static/dashboard.html` + `DASHBOARD_DESIGN_SPEC.md`（**未提交**）
- **keyrelay-ui React 版** — 喺 `/Users/sum/Downloads/keyrelay-ui`（**未入 repo**，zip 解壓）

---

## 3. Git / 測試
- 3 commits，全部已 push `origin/main`：
  - `5ea3053` Initial commit
  - `d761cc8` Phase 2（cross-provider fallback / cost-budget / multi-user JWT RBAC / streaming cost / jti）
  - `f0ec308` revoke + streaming cost + cumulative-usage fix + real E2E
- **115 tests** 收錄（`pytest --co`）

### 未提交文物（git status `??`）
- `AGENT_MANAGEMENT_DESIGN.md`（新）
- `DASHBOARD_DESIGN_SPEC.md`（新）
- `static/dashboard.html`（新）
→ 3 個文件未 commit/push，建議做完一輪後一併 commit。

---

## 4. 已知 gap / 阻礙
1. **server 跨 turn 被環境 kill** → live 驗證要同 turn 做 / 開頭先重起（唔影響 code，影響 demo）。
2. **IDE 連接狀態冇真 backend**（最大 gap，對齊 PRD 1.8）→ 下一個落手點。
3. request 未帶 agent 標籤 → Phase 1 連接狀態只能粗分（token 有活動=connected）。
4. 得 1 個 global proxy token → per-agent 監控粒度粗（Phase 2 才起 per-agent token）。
5. OpenCode 探測路徑 `~/.config/opencode/` 未實測確認（Phase 2 `expanduser` 時驗）。
6. **搜尋功能完全未做**（Phase 1a 漏項）。

---

## 5. 下一步（用戶排嘅順序）
**Vault → 用量追蹤 → 代理管理/IDE 連接 → 擴展**
- Vault / 用量追蹤：✅ 已完成
- **下一個 = IDE 連接狀態（agent-management Phase 1）**：`agents` 表 + CRUD + 手動新增 UI + 狀態燈；掃描/擴展留 Phase 2/3（已寫入 `AGENT_MANAGEMENT_DESIGN.md` 並跟 PRD 對齊）
- 建議：開工前先 commit 上述 3 個未提交文件，保持 git 整潔

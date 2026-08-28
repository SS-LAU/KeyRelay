# Phase 2E — Service Token（M2M 長期憑證）

> 落地日期：2026-08-14　狀態：✅ 已實作 + 已驗收（pytest 176 passed、真 TCP smoke ALL PASS）

## 1. 解決咩問題

改之前，KeyRelay 嘅 `/api` **只認人類**：

| 阻礙 | 後果 |
| --- | --- |
| 要人類 login 攞 JWT | ToolJet / WorkBuddy 冇「人」可以幫佢 login |
| 15 分鐘閒置自鎖（`UNLOCKED["dek"]=None`）| 一鎖，所有 `/api` 即刻 401，整合斷線 |
| `origin_guard` 硬檢 `Origin` header | M2M 客戶端根本冇 Origin → **一律 403**，就算 token 正確都死 |

即係 ①ToolJet Agent 面板 同 ③WorkBuddy webhook 兩條路都中招。

## 2. 設計決策（用戶 2026-08-14 確認）

- **粒度：每個 integration 一條 token** — ToolJet 一條、WorkBuddy 一條，出事可以單獨撤銷，唔會連累另一邊。
- **權限：最小權限、按 integration 分** — 唔用「一條萬能 key」。

Service Token 係**第三種憑證**，同另外兩種各自獨立：

| 憑證 | 用途 | 攞唔攞到 DEK | 閒置自鎖 |
| --- | --- | --- | --- |
| 人類 JWT | dashboard、所有寫入 / 解密 | ✅ 攞到 | ✅ 受管（15 分鐘）|
| per-agent proxy token | 只行 `/v1/*` proxy、做歸因 | — | vault 鎖 → 503 |
| **service token** | `/api` 讀取類 + webhook | ❌ **永遠攞唔到** | ❌ **豁免** |

關鍵安全推理：service token **唔會攞到 DEK**，所以佢由頭到尾都解密唔到任何 secret。既然佢摸唔到明文，「上鎖」對佢冇保護意義 → 可以安全地豁免 idle-lock。

## 3. Scope 白名單

```
health:read  metrics:read  dashboard:read  budget:read
agents:read  users:read    webhook:send    webhook:receive
```

白名單**冇任何 write scope**——即係 service token 結構上就唔可能寫入。

| Integration | 預設 scope |
| --- | --- |
| `tooljet` | health / metrics / dashboard / budget / agents / users `:read`（純讀）|
| `workbuddy` | health / metrics / dashboard / agents `:read` + `webhook:send` + `webhook:receive` |
| `custom` | `health:read`（要開權限就顯式傳 `scopes`）|

人類角色亦映射到同一套 scope（admin = 全開、viewer = 只讀），令人同機器行同一個授權判斷。

> 註：`webhook:*` scope 已預留，但 KeyRelay 目前**未有** webhook 端點。等 webhook 落地時直接掛 `_require_scope("webhook:receive")` 即可，唔需要再改憑證層。

## 4. 端點

管理端點全部 **admin + 人類專用**（service token 唔可以自我發卡 / 自我升權）：

| Method | Path | 說明 |
| --- | --- | --- |
| GET | `/api/service-tokens/scopes` | scope 白名單 + integration 預設（畀 UI 用）|
| POST | `/api/service-tokens` | 新增，**plaintext 只回一次** |
| GET | `/api/service-tokens` | 列表（永唔吐 plaintext / hash）|
| GET | `/api/service-tokens/{id}` | 單條詳情（含 `use_count` / `last_used`）|
| PATCH | `/api/service-tokens/{id}` | 改 name / scopes / active / expiry |
| POST | `/api/service-tokens/{id}/revoke` | 軟撤銷（即時失效、保留審計）|
| DELETE | `/api/service-tokens/{id}` | 硬刪除 |

已改為 scope 授權（人類 + service token 都行得）：
`/api/health` `/api/metrics` `/api/dashboard` `/api/budget` `/api/agents`(GET) `/api/users`(GET，人類仍然要 admin)

其餘所有端點**維持** `Depends(_auth)` = 人類專用，一行都冇放鬆。

## 5. 安全契約

1. 32-byte CSPRNG、hex 傳輸，**只存 sha256 hash**，`hmac.compare_digest` 常數時間比對（沿用 proxy_token micro-contract #1）。
2. plaintext 只存在於：①新增回應 ②瞬態 request memory ③client 自己嘅 config。
3. **`origin_guard` 豁免唔係後門**：只有「hash 對得上嘅有效 service token」才免檢 Origin。亂噏 `Authorization` header + 惡意 Origin 照樣 403 —— 唔可以純因為「有 header」就放行，否則等同拆咗 DNS rebinding 防線。
4. 撤銷 / 停用 / 過期即時生效（in-memory map 每次寫入後 reload）。
5. `expiry` 空 = 永不過期；否則 `YYYY-MM-DD`，過期當日之後失效。

## 6. 開卡步驟

⚠️ 本機 shell 有 `HTTP_PROXY` 環境變數，curl **一定要加 `--noproxy '*'`**，否則會送絕對 URL 做 request target，全部路由變 404。

```bash
# 0) 先用瀏覽器 login dashboard（http://127.0.0.1:18317），由 devtools 抄 session token
S=<你嘅 session token>
O=http://127.0.0.1:18317

# 1) ToolJet（純讀）
curl --noproxy '*' -s -X POST $O/api/service-tokens \
  -H "X-Session-Token: $S" -H "Origin: $O" -H 'Content-Type: application/json' \
  -d '{"name":"ToolJet Agent 面板","integration":"tooljet"}'

# 2) WorkBuddy（讀 + webhook）
curl --noproxy '*' -s -X POST $O/api/service-tokens \
  -H "X-Session-Token: $S" -H "Origin: $O" -H 'Content-Type: application/json' \
  -d '{"name":"WorkBuddy webhook","integration":"workbuddy"}'
```

回應嘅 `token` 欄位就係 plaintext，**只此一次**，即刻抄走。

客戶端之後只需要一個 header（兩個都得，等價）：

```
Authorization: Bearer <token>
# 或
x-api-key: <token>
```

唔需要 Origin、唔需要 CSRF、唔會被 15 分鐘自鎖踢走。

```bash
# 驗證（故意唔帶 Origin，模擬真 M2M）
curl --noproxy '*' -s $O/api/metrics -H "Authorization: Bearer <token>"
```

## 7. 驗收紀錄

- `pytest` → **176 passed**（原 158，新增 `tests/test_service_tokens.py` 18 條，零 regression）
- 真 TCP smoke（真 uvicorn + 真 socket，唔用 TestClient）→ **ALL PASS**，涵蓋：
  - 冇 Origin header 嘅 6 個讀取端點全部 200
  - WorkBuddy token 缺 `users:read` / `budget:read` → 403（最小權限生效）
  - 寫入端點 + 自我發卡 → 被擋
  - **上鎖後 service token 照 200；同時人類 JWT 照舊 401**（安全行為零放鬆）
  - 假 token + 惡意 Origin → 403
  - 撤銷即時生效，且唔影響另一條 token
  - `use_count` / `last_used` 有記錄

## 8. 檔案改動

| 檔案 | 改動 |
| --- | --- |
| `server/db.py` | `service_tokens` 表 + index；`SCOPES` / `ADMIN_SCOPES` / `READONLY_SCOPES` / `INTEGRATION_SCOPES`；`_SERVICE_TOKENS` map + `reload_service_tokens()`；`create/list/get/update/revoke/delete/resolve/touch_service_token`；`normalize_scopes` / `_svc_expired` |
| `server/main.py` | 開機 `reload_service_tokens()`；`_bearer_token()`；`origin_guard` M2M 豁免；`_auth` 補 scope 映射（維持人類專用）；`_require_scope(*scopes, human_admin=)`；6 個讀取端點改 scope 授權；`/api/service-tokens` 7 個管理端點 |
| `tests/conftest.py` | `clean_state()` 清 `service_tokens` + reload map |
| `tests/test_service_tokens.py` | 新增 18 條測試 |

## 9. 下一步（未做）

1. **Dashboard UI**：設定頁加「Service Token」卡片（發卡 / 列表 / 撤銷 / copy-once）。現時只能 curl 開卡。
2. **Webhook 端點**：`webhook:send` / `webhook:receive` scope 已預留，端點未起。
3. `PROGRESS.md` 內容已嚴重過時（仍寫 115 tests / 3 commits），建議重寫一次。

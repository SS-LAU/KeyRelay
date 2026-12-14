# KeyRelay 鑰驛

[![API Test Gate](https://github.com/SS-LAU/KeyRelay/actions/workflows/api-test.yml/badge.svg)](https://github.com/SS-LAU/KeyRelay/actions/workflows/api-test.yml)

> 本地 **API Key 中繼／保險庫**（proxy-based API-key vault）。security-critical：集中管密鑰、輪替、健康探測、速率隔離，對外只暴露一個 stable proxy endpoint。

## 一句話定位
KeyRelay 代理 `/v1/chat/completions` 等 LLM 請求，背後按供應商／模型選 key、做健康探測與 failover，並將明文 key 鎖喺 **in-memory DEK vault**（restart 要重新開鎖）。靈魂係 stable / always-on。

## 點跑（本地）
```bash
cd /Users/sum/Projects/KeyRelay
. .venv/bin/activate
KEYVAULT_OPENAI_URL=https://integrate.api.nvidia.com/v1 \
KEYRELAY_PROXY_TOTAL_DEADLINE=60 \
python -m server.main
# 預設 http://127.0.0.1:18317
```
- **開鎖**：`POST /api/login {"username":"sum","password":"<你的密碼>"}` → session JWT（vault 係 in-memory DEK，restart 後要再開鎖）。
- 改 upstream base URL 必須用 `KEYVAULT_OPENAI_URL` env + restart（`config.OPENAI_BASE_URL` import-time 凍結，**唔讀 credential 欄位**）。
- OpenAI 官方 API 喺部分地區封鎖，live 用 NVIDIA NIM / SiliconFlow 替代。

## 主要 Endpoint
| Endpoint | 用途 |
|---|---|
| `POST /api/login` · `/api/lock` | vault 開鎖／鎖定 |
| `GET /api/health` | `proxy_ready` + per-key health（Gateway 三態來源） |
| `GET /api/metrics` | 成功率 / `latency_ms.{p50,p95,p99}` / `failures_by_category` / token / budget |
| `GET /api/dashboard` | `total` + `expiring(30d)`（Triage 來源） |
| `GET /api/vault` · `POST/PUT/PATCH/DELETE /api/vault/{cid}` | 憑證 CRUD（注意：係 `/api/vault`，**唔係** `/api/keys`） |
| `GET /api/events` | 事件時間線（**已存在**，支援 `type`/`key_id`/`provider`/`limit`/`offset` 過濾） |
| `GET /api/budget` | 預算用量（**已存在**） |
| `GET /api/agents` · `/api/users` · `/api/providers/pricing-catalog` | 代理 / 用戶 / 供應商目錄 |
| `POST /v1/chat/completions` | 對外 proxy（用 `proxy_token` Bearer） |

> **Auth**：read endpoint 用 scope-gated（`health:read` 等），admin session JWT 已帶呢啲 scope；`/api/events`·`/api/vault` 用 session JWT（`_auth`）。前端記得帶 `Origin: http://127.0.0.1:18317`，否則 origin-guard 返 403。

## 測試
```bash
pytest -q                                   # 功能 + 性能（perf_sla marker）
pytest tests/test_perf_sla.py -m perf_sla   # 性能/SLA 門禁（含 PROXY_TOTAL_DEADLINE 測試）

# 負載（k6）：server 起 + vault 開鎖後
KEYRELAY_BASE_URL=http://127.0.0.1:18317 \
KEYRELAY_PROXY_TOKEN=<token> \
KEYRELAY_MODEL=openai/gpt-oss-20b \
k6 run tests/perf/chat_completions.js
```

## 文檔索引
- `design/` — UI 設計系統（Cobalt Vault 2.0 互動原型 + 設計方案 + 既有 DASHBOARD 規格）
- `docs/testing/` — API 測試計劃 + API 合約核對報告
- `docs/milestones/` — 各 Milestone / Phase 報告（歷史歸檔）
- `CLAUDE.md` — agent 協作慣例

## 開發者必讀約束
- **性能超時已根治**：`PROXY_TOTAL_DEADLINE`（預設 60s ＝ `PROXY_TIMEOUT`×2，env `KEYRELAY_PROXY_TOTAL_DEADLINE` 可覆寫）令 `handle()` 總體超時即返 504，消除 `30s × 3` 級聯 hang；60s 保留兩次 full attempt，唔會令 failover 未跑完就被 cut。
- **vault 係 in-memory**：DEK 唔落碟，restart 無 key，proxy 返 503 直到重新開鎖。
- **origin-guard**：跨站 / 錯 Origin 一律 403（DNS rebinding 防線），前端要同 Origin。
- **pre-push hook**（ECC）會跑 pytest，test 唔可以掛才 push。

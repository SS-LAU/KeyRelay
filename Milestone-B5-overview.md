# Milestone B5 — Observability / 結構化活動日誌 ✅

> 日期：2026-08-12 ｜ Gate：PASS ｜ 全 suite：62 PASS（舊 55 + B5 新 7），零回退

## 完成咗咩

B5 係純 observability gate，**唔使改 retry / selection / health 邏輯**，只加「安全嘅結構化 log」。

### 新增 `server/proxy/activitylog.py`
- `ActivityLog.record(event, **fields)` → 寫入 python `logging`（`keyrelay.activity`，NullHandler + `propagate=False`，唔污染 stdout）+ 可選 in-memory `capture`（測試用）。
- **formatter 層 security boundary（開發守則 #4）**：`_sanitize()` 強制
  - 禁 key 名：`secret / api_key / token / prompt / response / completion / messages / content / text / body / headers / raw / input / output / system` 等 → redact 成 `<redacted:forbidden-key>`
  - value scan：常見 secret 形態 `sk-...` / `sk-ant-...` / `Bearer ...` / `x-api-key: ...` → redact 成 `<redacted:secret-pattern>`
  - 唔 raise（唔可以令 request path 崩）；留 marker 方便審計 caller bug
- module-level 單例 `activity`，caller 唔使自己 new。

### 改 `engine.py`（只加 log，唔改控制流）
- 加 `from . import activitylog as actlog` + `_log()` helper。
- `handle()` / `handle_stream()` 喺四個決策點落 metadata log：
  - `key_selected`（key_id / key_name / provider / model / policy / attempt / request_id）
  - `request_success`（status / attempts）
  - `request_failure`（status / action / **category 唔係 message** / error_type）
  - `no_eligible_key`
- **絕不傳** `key.secret` / `incoming_body`（含 prompt） / upstream `response` content。失敗只記 `ne.category`（歸一化分類），絕不記 `ne.message`（可能含 upstream body）。

### 新增 `tests/test_logging.py`（7 項）
1. `test_no_secret_in_log` — 真 request 走 `engine.handle`，secret 唔出現喺任何 record ✅（spec 指定）
2. `test_no_prompt_in_log` — request body 含 prompt，prompt 唔出現 ✅（spec 指定）
3. `test_forbidden_keys_redacted` — formatter 層直接 redact
4. `test_secret_pattern_scan_redacted` — value scan 命中 redact
5. `test_metadata_recorded_on_success` — metadata 有正確落檔
6. `test_failure_logs_category_not_body` — 429 失敗只記 `category=rate_limit`，唔記 upstream body `"boom"`
7. `test_stream_success_logs_metadata` — `handle_stream` 路徑都 log 到 + 無 secret（用隔離 fake async client，因 httpx 0.28 MockTransport+stream 對 bytes 會 StreamConsumed，且 handle_stream 全 codebase 本來冇測試）

## 安全保證
- 即使 caller 誤傳 `secret=` / `prompt=`，formatter 層都會 redact → log 路徑唔係靠 caller 自律。
- 測試證明：跑完整 request 後，secret / prompt / upstream body 都唔會出現喺 log。

## 下一步
- **B6 Config Generator**（token reveal-once / rotate / 唔落 plaintext DOM）→ `test_config.py::test_token_not_plaintext`。
- 之後：**真實 Claude Code / OpenAI-compatible client E2E gate**（Milestone B Exit Gate）先係真正產品驗收。
- 保持「一個 risk domain 一個 gate」節奏，唔好一次過做 B6。

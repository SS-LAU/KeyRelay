# Milestone B2 — Failure / Retry / Failover / Cooldown ✅

> **Gate**：所有 retry/failover 測試 PASS + A/B1/QC **39 項**保持 PASS（零迴歸）。
> **日期**：2026-08-12

## 核心：三權責嚴格分離（唔越界）

| 組件 | 職責 | 唔做咩 |
|---|---|---|
| `KeyPool.select()` | 由 eligible keys 揀一個 | 唔知點解 request 失敗 |
| `FailureClassifier.classify()` | 食 `status_code / NormalizedError / exception` → action | 唔解析 provider JSON |
| `RetryController` | per-request budget + stream 標記 | 唔知 round-robin 點做（無 `KeyPool.failover()`） |

`Provider adapter` 自負 `raw upstream error → NormalizedError`（含 `retry_after`），generic classifier 唔好入去讀 OpenAI/Anthropic body。

## 改動檔案

- `server/proxy/provider.py`
  - `NormalizedError(status, category, message, retry_after)`
  - `FailureAction` enum：`SUCCESS / DISABLE / COOLDOWN / NO_FAILOVER / RETRY`（`FailureClass` 向後兼容 alias）
  - `FailureClassifier.classify(status_code, provider_error, exception) -> FailureAction`
  - `normalize_error` 改返 `NormalizedError`，抽 `Retry-After` header（provider 自負）
- `server/proxy/keypool.py`
  - 新增 `mark_cooldown / mark_disabled / record_success / record_failure`，全部 `asyncio.Lock` 保護
  - Key 物件保持無 `attempt / retry_count / request_id`（invariant #2）
- `server/proxy/retry.py`（新）
  - `RetryController(request_id, max_attempts)`：`can_attempt / register_attempt / mark_stream_started / backoff`（exp + jitter）
- `server/proxy/engine.py`
  - `handle` → retry loop：`select → send → classify →` SUCCESS 返 / NO_FAILOVER 停 / DISABLE|COOLDOWN|RETRY 更新 KeyPool 態後揀下一條 key
  - 單 key 429 → cooldown → 無 eligible → 保留上游 429（唔變 503）
  - `handle_stream` → 守 SSE boundary：未發 data 可 failover；已發 data 斷線 → terminate + `event: error`，唔透明跳 key
  - 退避 `await asyncio.sleep(controller.backoff())`
- `server/config.py`：加 `PROXY_MAX_ATTEMPTS=3` / `PROXY_RETRY_BACKOFF_BASE/MAX` / `PROXY_DEFAULT_COOLDOWN=60` / `PROXY_SELECTION_POLICY`
- `docs/04-proxy.md §3 / §5`、`CHANGELOG.md [0.2.0-rc7]`、`docs/05-roadmap.md`

## 測試（`tests/test_retry.py` 12 項 + contract 更新）

`pytest` **39 passed**（A 15 + B1 9 + QC 3 + B2 12）。

重點鎖死：
- `attempts == 3`（`K1→500→K2→500→K3→200`）
- 單 key 全 500 → budget 用晒就停（唔無限 loop）
- 429 → cooldown，無 eligible key → 保留 429 狀態
- 401 → disable key
- 400 → 唔 failover（連 K2 都唔試）
- **cross-key retry leak**：request A 嘅 key cooldown（global）影響 B，但 B 嘅 attempt（local）獨立；Key 物件無 `attempt/request_id`
- SSE boundary 實作（first data chunk 才設 `stream_started`）

## 下一步

可入 **B3（Health enum 成熟化 + Cooldown 觀察 / `/v1/models` 擴 metadata）** 或按原議程推 **B4（50 並發選擇正確性 + cooldown 無 race）**。
仍待 **真實 Claude Code / OpenAI-compatible client E2E**（B Exit Gate）才能真正由「有 retry 邏輯」變成「可用 Local AI Gateway」。

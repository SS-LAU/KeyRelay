# KeyVault / KeyRelay — Milestone B1 交付總結（Key Selection）

> B1 只做 key selection，**完全唔處理** failure / retry / cooldown update / health update。四個 strategy + `SelectionResult` + eligibility filter，守死 B1 三條 boundary。

## 做咗乜（對應你 B1 DoD）

### `keyrelay/server/proxy/keypool.py`
- **`SelectionPolicy` enum**：ROUND_ROBIN / FAILOVER / WEIGHTED / LEAST_FAILURE
- **`HealthState` enum**：HEALTHY / DEGRADED / RATE_LIMITED / DISABLED / UNKNOWN（內部態用 enum，UI 才 map emoji）
- **`Key` dataclass（擴展）**：新增 `priority / weight / cooldown_until / health / failure_count / success_count` —— 全部係 **Key state（global）**，冇任何 retry field
- **`SelectionResult`**：`key_id / provider / selection_strategy / selection_reason / key` —— 保留 selection metadata 畀 B5 observability
- **`KeyPool.select(policy, provider)`**：concurrency-safe，逐策略選法：
  - ROUND_ROBIN：`eligible[cursor % len]`，cursor 只喺 eligible 範圍內推（disabled/cooldown 唔消耗 slot）
  - FAILOVER：eligible 按 `priority ASC → id ASC` 揀首選；stateless，每次 request 由首選開始
  - WEIGHTED：smooth weighted round-robin（Nginx 式），**deterministic scheduling，唔用 random**
  - LEAST_FAILURE：`failure_count ASC → priority DESC → id ASC`
- **eligibility filter**：`enabled and cooldown_until <= now`；disabled / cooldown key 唔入選
- **A 兼容**：`get_key(provider)` 保留，delegate 到 `select(ROUND_ROBIN)`

### 三條 boundary（守死）
1. **KeyPool 唔知「點解 request 失敗」** —— `select()` 唔寫 failure/cooldown/health
2. **RetryController（B2）唔知 round-robin 點實作** —— selection 邏輯全封喺 KeyPool
3. **Provider 唔知有幾多條 key** —— adapter 只收單條 `key.secret`

### `keyrelay/tests/test_keypool.py`（9 項）
`test_round_robin` / `test_failover` / `test_weighted` / `test_least_failure` / `test_disabled_excluded` / `test_cooldown_excluded` / `test_deterministic_tiebreak` / `test_selection_does_not_mutate_retry_state` / `test_concurrent_select_threadsafe`

## 測試
- `pytest -q` → **24 passed**（A 15 + B1 9），零迴歸

## B1 Gate
> ✅ 所有 selection tests PASS，且 A 15 tests 保持 PASS。**可入 B2。**

## 未做（B2 起）
RetryController（per-request budget=3）/ FailureClassifier（`classify(status, NormalizedError, exception)`）/ cooldown 觸發 / health update / SSE boundary / 50 並發正確性 / Observability / Config Generator / 真實 Claude Code E2E。

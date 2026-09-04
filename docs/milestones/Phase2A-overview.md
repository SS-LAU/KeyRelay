# Phase 2A — Smart Router（動態模型選擇 + 跨 Provider Fallback）

**Status**: ✅ COMPLETED
**結案文件日期**: 2026-09-04（代碼與測試早於此日期就位；本文件補結案標記）
**Tests**: 16 PASS（`tests/test_model_alias_fallback.py` 10 + `tests/test_route_policy.py` 6）
**Full Suite**: 299 PASS，零回退

---

## 交付物

| 檔案 | 用途 |
|------|------|
| `server/proxy/router.py` | Smart Router 核心：`Router` class + `MODEL_CAPABILITIES` + `MODEL_ALIASES` + pricing |
| `server/proxy/engine.py` | 啟動 `init_router(POOL)`；`handle()` + `handle_stream()` 改 call `select_model_and_key()` |
| `server/proxy/routes.py` | `GET /v1/models` 動態聚合（走 `Router.get_available_models()`） |
| `tests/test_model_alias_fallback.py` | 10 tests：alias 解析 / wildcard auto / 跨 provider fallback |
| `tests/test_route_policy.py` | 6 tests：Router 委派 KeyPool（LEAST_FAILURE / COST policy） |

---

## 設計原則（三權分離不變）

- Router 只負責決策：`(requested_model, task_type) -> (selected_model, selected_key, provider)`
- 執行層（retry / failover / selection）仍由 engine + RetryController + KeyPool 負責
- `Router != KeyPool.select() != RetryController`

---

## 核心能力

1. **模型 alias 解析**（virtual→real 雙向，`gpt-4 -> gpt-4o`；`model_match_candidates` 雙向候選）
2. **explicit model+provider 精確匹配** healthy key
3. **model=auto** -> 按 task_type + healthy key 數最多 + 成本最低選預設 model（`_pick_default_model`）
4. **跨 provider 同能力 fallback**（`_find_alternative_model`，Step 3，只限不同 provider）
5. **成本優先排序**（`SelectionPolicy.COST`）或委派 `KeyPool.select_sync`（其餘政策）
6. **`/v1/models` 動態聚合**所有 healthy key 的 model（`get_available_models`）
7. **成本估算**：`pricing_for` / `estimate_cost` / per-cred override（`set_cred_pricing` / `pricing_for_cred`）

---

## 接線證據（代碼即事實）

- `server/proxy/engine.py:68` `init_router(POOL)` 啟動建單例
- `server/proxy/engine.py:404-437`（chat 路徑）+ `:551-566`（stream 路徑）call `rtr.select_model_and_key(...)`，取代 legacy `POOL.select`
- `server/proxy/routes.py:52` `GET /v1/models` -> `rtr.get_available_models()`，legacy `db.list_provider_models()` fallback
- 無 router 時（global `router=None`）落 legacy branch，保證向後相容

---

## 測試覆蓋

| Test file | 驗證內容 |
|-----------|----------|
| `tests/test_model_alias_fallback.py` | alias 雙向 match / `auto` wildcard / 跨 provider fallback skip 同 provider / 無 key 返 `None` |
| `tests/test_route_policy.py` | Router 委派 KeyPool（`LEAST_FAILURE` / `COST`）決策正確 |

---

## 與 Milestone C 關係

- **Milestone C**（C1 Metrics / C2 Google·Custom adapter / C3 Dashboard）已於 2026-08-13 全數完成 ✅
- Phase 2A Smart Router 係 C3 文末寫嘅「下一步 -> Phase 2: Smart routing」嘅落地；現已就位
- 兩者均非待辦，專案已進到 Phase 2F / 3 / 4 / 5 / 6

---

## 下一步 / 已知邊界

- 跨 provider fallback 只在「無 exact model 匹配」觸發；同 model 內 failover 靠 `exclude_key_ids` 換 key（設計如此，符合三權分離）
- Phase 2B 跨 provider fallback 標注已實作於 `_find_alternative_model`
- **冇正式 PRD 文件在 repo**（代碼註解引用 PRD §3 / §4 章節號，但無 PRD 實體）；本 milestone 以代碼 + 測試為 source of truth

---

## 變更紀錄

- 新增 `server/proxy/router.py`（~377 行）
- 修改 `server/proxy/engine.py`：`init_router` + `handle` / `handle_stream` 接 Router
- 修改 `server/proxy/routes.py`：`/v1/models` 走 Router
- 新增 `tests/test_model_alias_fallback.py`、`tests/test_route_policy.py`

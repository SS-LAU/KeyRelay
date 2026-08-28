# Milestone B4 — Concurrency（併發）Overview

**日期**：2026-08-12
**狀態**：✅ PASS（5 項 B4 測試 + 全 suite 55 PASS，零回退）

---

## B4 係咩

B4 = 併發（Concurrency）gate。驗證喺 50 個 request 同時打入 KeyPool 嗰陣：

1. **Selection 唔會 race** — round-robin cursor 喺 `asyncio.Lock` 下原子更新，50 次選擇要精確 10/10/10/10/10，絕唔可以某條 key 被大量重複揀中。
2. **Cooldown 唔會被 race 漏睇** — cooldown 緊嘅 key 唔會被新 request 揀到（eligibility filter 同 cursor 一樣喺把鎖入面）。

B4 **唔使改任何 production code**：把鎖（B1 `KeyPool.select`）+ derived `health_state()`（B3）已經就位，B4 純粹係測試 gate 驗「把鎖真正有用」。

---

## 完成定義（DoD）對照

| 項 | 規格要求 | 測試 | 結果 |
|---|---|---|---|
| 50 併發選擇正確性 | 5 keys / 50 同時 request，round-robin 接近 10/10/10/10/10 | `test_fifty_concurrent_selects_even_distribution` | ✅ 精確 10/10/10/10/10 |
| 唔可以 race 令 key1 被重複揀中 | cursor 原子更新 | 同上 | ✅ |
| cooldown key 唔被新 request 揀到 | 真正驗證 `asyncio.Lock` 有冇價值 | `test_concurrent_select_excludes_pre_cooldown_key` / `test_concurrent_new_requests_skip_cooldown_key` / `test_concurrent_cooldown_set_by_request_then_respected` | ✅ |

---

## 測試清單（`tests/test_concurrency.py`，5 項）

1. **B4-1** `test_fifty_concurrent_selects_even_distribution` — 50 併發 `select()`，精確 10/10/10/10/10。
2. **B4-2** `test_concurrent_select_excludes_pre_cooldown_key` — key2 預先 cooldown + 50 併發 → 0 揀 key2；其餘 13/13/12/12。
3. **B4-3** `test_concurrent_new_requests_skip_cooldown_key` — 先落 cooldown 再 50 併發新 request → 全部 skip key2；斷言 `health_state()==RATE_LIMITED`（B3 derived）。
4. **B4-4** `test_fifty_concurrent_handle_fairness` — 50 併發 `engine.handle`（全 200 + latency）→ 每 key 精確用 10 次（整鏈併發，含 `record_success` 鎖）。
5. **B4-5** `test_concurrent_cooldown_set_by_request_then_respected` — wave1 用 key2→429 觸發 cooldown → wave2 45 併發全 skip key2。

---

## 設計守則（冇擴 scope）

- **冇改 production 邏輯**：`KeyPool.select` / `mark_cooldown` / `health_state` 沿用 B1/B3。
- **斷言用 B3 `health_state()`**（enum，唔用 emoji）。
- **selection 與 failure/retry/cooldown 依然分離**：測試只驗 select() 併發正確性 + cooldown 唔會被 race 漏睇。
- Invariant #2（Key state ≠ Request retry state）繼續守死：冇喺 `Key` 加任何 retry field。

---

## 下一步

**B5 — Observability**：結構化 activity log，只記 metadata，絕唔記 secret / prompt / response / completion（security-safe）。`（test_logging.py::test_no_secret_in_log / test_no_prompt_in_log）`

> 維持「一個 risk domain 一個 gate」節奏；B5 係另一個獨立風險域，唔好同 B4 一齊做。

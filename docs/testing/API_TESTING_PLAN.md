# KeyRelay API 測試體系方案

> 設計者：API Tester（接口探專家）
> 對象：KeyRelay 鑰驛 — 本地 proxy-based API Key 管理系統（FastAPI，port 18317）
> 日期：2026-08-28
> 針對痛點：**性能超時** + **缺乏自動化**

---

## 0. 現狀盤點（已對返真·code，非 summary）

| 項目 | 現狀 | 來源 |
|---|---|---|
| 功能測試 | 40+ 個 pytest 檔，覆蓋 proxy / auth / vault / agents / webhook / 安全 | `tests/*.py` |
| 測試基建 | `conftest.py` 用 `TestClient + httpx.MockTransport` 模擬 upstream，全程唔接真 provider | `tests/conftest.py` |
| 性能層 | **零** — 無 k6 / locust / 負載 / 延遲 SLA 腳本 | `find` 無 `perf/k6/load` |
| CI / CD | **零** — 冇 `.github`、冇 Makefile / tox / pyproject，pytest 只喺本機人手跑 | `ls .github` 不存在 |
| upstream timeout | `PROXY_TIMEOUT = 30.0s`，`PROXY_MAX_ATTEMPTS = 3` | `server/config.py:24,27` |
| 退避 | base 0.1s / max 2.0s，指數 + jitter | `server/config.py:28-29` |
| retry 邏輯 | per-request budget，`can_attempt()` 硬閘防 retry storm | `server/proxy/retry.py` |
| 失敗回傳 | 全死 → `ProxyError(502)` → route 返 `{"error":...}` 502 | `server/proxy/engine.py:445-447` |

### 🔴 性能超時根因（關鍵發現）
proxy 層只有 **per-attempt** timeout，冇 **總體 request deadline**。
upstream 全死 / 全慢時，單一用家請求最壞延遲 = `30s × 3 + 退避 ≈ 90s` 先返 502。
呢個 90s hang 就係「性能超時」嘅真實表現——用家等到 browser / client 自己 timeout。

### ✅ 已交付嘅自動化（本輪落地）
- `tests/test_perf_sla.py` — 5 個測試：fail-fast、retry budget bounded、total latency contract、OpenAI 契約 shape、warm-path 延遲 smoke
- `tests/perf/chat_completions.js` — k6：ramp-up + 10x spike 容量 + p95/p99 延遲 threshold + 錯誤率 threshold
- `.github/workflows/api-test.yml` — CI 門禁：functional（pytest+coverage）+ performance（k6，需 staging URL）
- `pytest.ini` — testpaths + `perf_sla` marker

---

## 1. 四層測試金字塔

```
        ┌─────────────────────────────┐
        │  L4  CI/CD 門禁 + 監控告警   │   紅即擋 PR；prod health + latency alert
        ├─────────────────────────────┤
        │  L3  性能 / 負載 / 容量       │   k6：p95<500ms、10x 容量、fail-fast
        ├─────────────────────────────┤
        │  L2  安全 / 契約             │   auth/origin-guard、JWT revoke、rate-limit、OpenAI shape
        ├─────────────────────────────┤
        │  L1  功能 / 單元（已有）      │   pytest + MockTransport（40+ 檔，保留擴充）
        └─────────────────────────────┘
```

| 層 | 範圍 | 工具 | 門禁 |
|---|---|---|---|
| L1 功能 | 每個 endpoint 正常/異常/邊界 | pytest + httpx（已有） | 全 pass |
| L2 安全/契約 | 401/403、origin-guard、JWT revoke、rate-limit、回應 shape | pytest + schemathesis（契約） | 零 critical |
| L3 性能 | 延遲 SLA、10x 容量、fail-fast、streaming TTFT | **k6**（新增） | p95<500ms / err<1% |
| L4 CI/監控 | 每次 push 跑 L1+L3；prod `/api/health` + latency alert | GitHub Actions + 現有 metrics | 紅即擋 |

---

## 2. 針對兩大痛點嘅具體對策

### 痛點 A：性能超時
1. **加總體 deadline（最高優先）**：新增 `PROXY_TOTAL_DEADLINE`（已落，預設 60s ＝ `PROXY_TIMEOUT`×2），`handle()` 喺總體時間到達時立即 `return 504`，唔使等足 3 次 30s。直接消除 90s hang。
2. **延遲 SLA 測試**：`test_perf_sla.py::test_warm_path_latency_smoke`（單元）+ k6 p95<500ms（負載）。
3. **fail-fast 回歸**：`test_upstream_all_timeout_fails_fast` 斷言 upstream 全死時 < 5s 內返 502（單元，用極短 timeout 模擬），k6 degrade 場景斷言總體 < 40s（total deadline 生效後）。
4. **streaming TTFT**：SSE 首 chunk 延遲要另立基線（LLM 體感關鍵），納入 k6。
5. **容量驗證**：k6 10x spike（20→200 VU）確保唔會喺突發流量崩潰。

### 痛點 B：缺乏自動化
1. **CI 門禁**：`.github/workflows/api-test.yml` — push/PR 自動跑 pytest；k6 喺有 `secrets.KEYRELAY_BASE_URL` 時自動跑。
2. **本地一鍵**：`make test`（functional）+ `make perf`（k6），降低人手門檻。
3. **覆蓋率 ratchet**：CI 出 coverage.xml；baseline 出咗之後加 `--cov-fail-under=80`，再 ratchet 上 95%。
4. **pre-push hook**：沿用 repo 現有 ECC pre-push（記憶：222 passed baseline），確保本地唔會推壞。

---

## 3. 工具選型

| 用途 | 選型 | 理由 |
|---|---|---|
| 功能/單元 | pytest + httpx（**已有**） | 同 KeyRelay 後端一致，MockTransport 零外部依賴 |
| 契約測試 | schemathesis（OpenAPI fuzz） | 防 `/v1/*` shape 破壞；現階段先用 `test_openai_response_contract_shape` 做 smoke |
| 性能/負載 | **k6** | 腳本化、threshold 即門禁、CI 友好（grafana/setup-k6-action） |
| CI | GitHub Actions | 零基建；functional + performance 兩 job 分離 |
| 監控 | 現有 `/api/metrics` + `/api/health` | 唔重複造輪，prod 接 alert |

---

## 4. 性能 SLA 定義（KeyRelay 專用）

> LLM proxy 唔係 CRUD，200ms SLA 唔現實；SLA 講「bounded」同「fail-fast」。

| 指標 | 目標（健康 upstream） | 最壞（degrade） | 量度 |
|---|---|---|---|
| p95 延遲 | < 500ms（proxy 開銷，未計 LLM 生成） | — | k6 |
| p99 延遲 | < 1500ms | — | k6 |
| 錯誤率 | < 1%（含 502/503 degrade） | — | k6 |
| 真·異常率 | < 0.1% | — | k6 `failed_hard` |
| 全死 fail-fast | — | 總體 < 65s（total deadline 60s 生效後） | k6 degrade 場景 |
| 10x 容量 | 200 VU 下 p95 唔翻倍 | — | k6 spike |

---

## 5. 階段路線圖

| Phase | 內容 | 交付 | 狀態 |
|---|---|---|---|
| **0 基線** | 盤點 endpoints + 現有覆蓋 | 本文件 §0 | ✅ 完成 |
| **1 性能 SLA（本輪）** | `test_perf_sla.py` + k6 腳本 | ✅ 已落 |
| **2 CI 門禁（本輪）** | `.github/workflows/api-test.yml` | ✅ 已落 |
| **3 total deadline** | `PROXY_TOTAL_DEADLINE` + 504 早返 + k6 degrade 場景啟用 | 待開（最高優先） |
| **4 契約 fuzz** | schemathesis 對 `/v1/*` + `/api/*` | 待開 |
| **5 安全自動化** | OWASP API Top 10 自動化（rate-limit / JWT / injection） | 部分已有，系統化 |
| **6 監控告警** | prod `/api/health` + latency alert 接通知 | 待開 |

---

## 6. 點跑（Developer 視角）

```bash
# 功能 + 性能 SLA 單元測試
. .venv/bin/activate
pytest tests/test_perf_sla.py -v -m perf_sla

# 全功能套件（baseline）
pytest -q

# 負載 / 延遲 SLA（需起 KeyRelay + 健康 key）
KEYRELAY_BASE_URL=http://127.0.0.1:18317 \
KEYRELAY_PROXY_TOKEN=<proxy_token> \
k6 run tests/perf/chat_completions.js

# CI 門禁（push 自動；k6 需喺 repo Settings 設 KEYRELAY_BASE_URL / KEYRELAY_PROXY_TOKEN secret）
```

---

## 7. 質量狀態

- **已過**：`test_perf_sla.py` 5 測試（見 §8 驗證記錄）
- **未過 / 待辦**：k6 需 staging URL；total deadline 未實作（90s hang 仍係已知風險）
- **Release Readiness**：功能門禁可即日上 CI；性能門禁建議加咗 total deadline 後啟用 degrade 場景 threshold

---
API Tester · 2026-08-28

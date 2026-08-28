# Milestone C2 — Google / Custom Provider Adapter

**Status**: ✅ COMPLETED (2026-08-13)
**Tests**: 8 PASS (`tests/test_provider_contract.py`: 6 original + 2 new roundtrip)
**Full Suite**: 88 PASS, 零回退

---

## 交付物

| 檔案 | 用途 |
|------|------|
| `server/proxy/provider.py` | 新增 `GoogleAdapter` + `CustomAdapter`；註冊到 `ADAPTERS` registry |
| `tests/test_provider_contract.py` | 新增 `test_google_parse_and_format_roundtrip` / `test_custom_parse_and_format_roundtrip` |

---

## 新增 Adapter 詳情

### 1. GoogleAdapter (`google`)
**Google Generative Language API (Gemini)**

| 項目 | 內容 |
|------|------|
| **Endpoint** | `/v1beta/models/generateContent` |
| **Auth** | `x-goog-api-key: <secret>` |
| **Request format** | `contents[]` + `generationConfig` + `systemInstruction` |
| **Response format** | `candidates[0].content.parts[0].text` |
| **Usage** | `usageMetadata.{promptTokenCount,candidatesTokenCount,totalTokenCount}` |
| **Default models** | `gemini-1.5-pro`, `gemini-1.5-flash`, `gemini-2.0-flash-exp` |

**關鍵轉換邏輯**：
- OpenAI `system` role → Google `systemInstruction`
- OpenAI `assistant` role → Google `model` role
- OpenAI `max_tokens` → Google `maxOutputTokens`
- Usage tokens: `promptTokenCount` / `candidatesTokenCount` → 內部 `prompt_tokens` / `completion_tokens`

### 2. CustomAdapter (`custom`)
**自訂 OpenAI-compatible endpoint** (SiliconFlow, Together.ai, Fireworks, 本地 vLLM 等)

| 項目 | 內容 |
|------|------|
| **Endpoint** | `/chat/completions` (同 OpenAI) |
| **Auth** | `Authorization: Bearer <secret>` |
| **Request/Response** | 完全同 OpenAI format |
| **Default models** | `["auto"]` (用家自行配置) |

---

## Contract 測試覆蓋

所有 4 個 adapter 均通過同一組 contract 測試：

| 測試 | 驗證內容 |
|------|----------|
| `test_all_adapters_present` | 4 個 adapter 都註冊在 `ADAPTERS` |
| `test_openai_parse_and_format_roundtrip` | OpenAI roundtrip |
| `test_anthropic_parse_and_format_roundtrip` | Anthropic roundtrip |
| `test_google_parse_and_format_roundtrip` | **新增** Google roundtrip |
| `test_custom_parse_and_format_roundtrip` | **新增** Custom roundtrip |
| `test_normalize_error_consistent_across_adapters` | 所有 adapter 對同 status 回同 category |
| `test_classify_status_canonical` | 狀態碼分類一致 |
| `test_health_check_runs_and_returns_dict` | health_check 可運行回 dict |

---

## 架構合規性

✅ **Provider adapter ≠ KeyRelay business logic** (Invariant #3)
- Adapter 只負責 protocol 轉換：Client format ↔ Provider format
- Failover / retry / selection 完全在 engine/keypool，adapter 完全不知情

✅ **NormalizedError 歸一化** — 所有 adapter 實作 `normalize_error(status, body, headers)`，回統一 `NormalizedError(category, retry_after)`，classifier 只食 category

✅ **無 if-elif 分支** — engine 用 `get_adapter(provider)` 取 instance，所有 protocol 差異封喺 adapter 內

---

## 使用方式

```bash
# 加 Google key
curl -X POST /api/vault \
  -H "X-Session-Token: ..." -H "X-CSRF-Token: ..." \
  -d '{"name":"my-gemini","provider":"google","secret":"GOOGLE_API_KEY","models":["gemini-1.5-pro"]}'

# 加 Custom (SiliconFlow 等) key
curl -X POST /api/vault \
  -H "X-Session-Token: ..." -H "X-CSRF-Token: ..." \
  -d '{"name":"siliconflow","provider":"custom","secret":"sk-xxx","models":["Qwen/Qwen2.5-72B-Instruct"]}'
```

然後 client 照常打 `/v1/chat/completions` (custom) 或經 router 自動分發。

---

## 下一步

Milestone C **全數完成** ✅ (C1 Metrics / C2 Google+Custom / C3 Dashboard)

**Phase 1b 完結** — KeyRelay 現在是一個 production-ready Local AI Gateway：
- Proxy Token lifecycle + 401/503 ordering + Lock state machine
- Key Selection (4 strategies) + Concurrency-safe (50 concurrent verified)
- Failure Classifier + Retry Controller + Failover (per-request budget, cross-key isolation)
- Health State (enum) + Cooldown + `/api/health`
- Structured Activity Log (security-safe, no secrets)
- Config Generator (reveal-once, token never in DOM)
- Metrics (request/tokens/latency per-key/provider) + `/api/metrics`
- Dashboard UI (consumes /api/health + /api/metrics)
- 4 Providers: OpenAI / Anthropic / Google / Custom
- 88 tests, zero regressions
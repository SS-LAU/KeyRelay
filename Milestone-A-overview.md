# KeyVault / KeyRelay — Milestone A 交付總結

> Phase 1b 第一個 milestone（Proxy Skeleton）已實作，`pytest` 15 項全 PASS。
> 產品定位收斂為 **本機 AI API Gateway**（KeyVault = 產品 / KeyRelay = 代理引擎）。

## 做咗乜（對應你批准嘅 4 個 micro-contract + A1–A6）

### 文檔鎖死（4 micro-contract）
1. **Token 生成/hash 方案** — `docs/02-architecture §7.1` + `docs/03-security §2.1`：32B CSPRNG、hex、持久化 = `SHA-256(token)`、constant-time 比、plaintext 只存 3 處、禁止 user-defined token。
2. **PROXY_READY 不變式** — `docs/02-architecture §6.1`：四條件同時成立才升 READY；0 key 留 UNLOCKED（唔入 500）。
3. **明文 key runtime** — `docs/03-security §2.3` + `SECURITY.md 原則#4`：KeyPool 只持一份、lock 即 discard、誠實講 Python 唔保證 memory zeroization。
4. **canonical source** — `docs/04-proxy.md` 頂部 🔒 聲明鎖死 failure/routing 語意唯一權威；`docs/01-product §3.1` 只引用；UI 活動統一叫 **Recent Activity**（唔叫「請求/回應除錯」）。

### 代碼（Milestone A）
- `server/proxy/provider.py` — Provider 抽象 + OpenAI/Anthropic adapter，normalized `NormalizedRequest/Response`，**禁 if-elif**。
- `server/proxy/keypool.py` — concurrency-safe（`asyncio.Lock`），單份 runtime，lock 即 clear。
- `server/proxy/engine.py` — 狀態機 + token 驗證 + `PROXY_READY` 不變式 + 請求轉發（含 SSE pass-through）。
- `server/proxy/routes.py` — `/v1/chat/completions` + `/v1/messages` + `/v1/models`（configured mapping only）。
- `server/main.py` — `proxy_guard` middleware（loopback → auth **401** → state **503** → route）；`/api/proxy-token/rotate`；lock 清 KeyPool；unlock/key CRUD 刷新 pool。
- `server/crypto.py` — `gen_proxy_token / hash_proxy_token / verify_proxy_token`（SHA-256 + constant-time）。
- `server/db.py` — provider/models 欄、proxy token hash、解密 key loader。

## 測試（15 PASS）
- `tests/test_provider_contract.py` — 所有 adapter 過同一 contract（parse/serialize/parse_response/format/normalize_error/health）。
- `tests/test_proxy.py` — token 只顯一次 + 只存 hash + 唔留 plaintext / 輪換舊失效 / **401 必先於 503**（含 LOCKED+wrong→401）/ OpenAI+Anthropic 路由 / models / 0 key→503 / lock 清 pool。

## 驗證（live）
- `/v1` 無 token → `401` ✓
- `lsof` 確認只 LISTEN `localhost:18317` ✓（/api 需帶 Origin header 係預期，非 bug）

## 未做（Milestone B）
KeyPool 選擇策略 / SSE retry boundary / failover(FailureClassifier) / cooldown / health 狀態 / 50 並發 / 結構化 log / Config Generator。完成標誌：Claude Code 經 `127.0.0.1:18317/v1` 用多 Key，遇 429/401/timeout/SSE disconnect/LOCK 行為可預期。

server 現已背景起到 `http://127.0.0.1:18317/`（新代碼）。

---

## Milestone A Gate Review（用家，2026-08-12）

- **結果：PASS ✅，唔使返工 A。**
- 評審項：Token lifecycle 🟢 / 401-503 ordering 🟢 / PROXY_READY invariant 🟢 / Provider abstraction 🟢 / KeyPool memory boundary 🟢 / `/v1` routes 🟢；SSE / Concurrency / Failure semantics / Observability / Config Generator 留 B 係正確。
- **Milestone B = GO 🟢**，但加 6 個「不阻塞 A、B 必須鎖死」嘅驗收點（B1–B6），已落入 `Phase-1b-spec.md` 與 `docs/04-proxy.md` / `docs/02-architecture.md`。
- B 唔可以一次過全做，拆 **B1 Key Selection → B2 Failure/Retry → B3 Health/Cooldown → B4 Concurrency → B5 Observability → B6 Config Generator**。
- 三條 invariants 必守：UI Session≠Proxy Token / Key state≠Request retry state / Provider adapter≠KeyRelay business logic。
- 真正完成標誌：真實 Claude Code → 127.0.0.1:18317/v1 → Key#1 429 cooldown → Key#2 success → lock 503 → unlock rebuild 跑通。


# KeyRelay 端到端智能測試與品質保障 (QA) 評估報告

> **報告編號 (Trace ID)**: `TRC-QA-KEYRELAY-20260910-01`  
> **測試目標項目**: `KeyRelay` (路徑: `/Users/sum/Projects/KeyRelay`)  
> **評估基準規約**: 智能測試與質量保障協同智能體 (Skill 732672)  
> **評估日期**: 2026-09-10  
> **品質門禁狀態**: **YELLOW**（附條件放行，核心功能完備，但需關注性能超時阻斷與特定邊界問題）

---

## 1. 專案背景與架構全貌 (Architecture & System Overview)

KeyRelay 是一個面向本機/內網的高安全性 **API Key 保險庫與智能代理中繼網關** (Proxy-based API-key Vault & Smart Router)，主要解決大模型 API 密鑰散落、跨模型 Failover、速率限制隔離及請求成本管控問題。

```
[Client / IDE / AI Agent]
          │
          │ Bearer <proxy_token> / X-Session-Token
          ▼
┌────────────────────────────────────────────────────────┐
│                      KeyRelay 閘道                     │
│  ┌──────────────────┐         ┌─────────────────────┐  │
│  │   origin_guard   │ ──────> │     proxy_guard     │  │
│  └──────────────────┘         └─────────────────────┘  │
│                                           │            │
│  ┌──────────────────┐         ┌───────────▼─────────┐  │
│  │   Smart Router   │ <────── │  Proxy Engine (FastAPI)│
│  │  - Model Alias   │         └─────────────────────┘  │
│  │  - Cost/RR Policy│                     │            │
│  └──────────────────┘         ┌───────────▼─────────┐  │
│                               │ KeyPool & HealthMgr │  │
│                               │ - Circuit Breaker   │  │
│                               │ - Cooldown Scheduler│  │
│                               └─────────────────────┘  │
│                                           │            │
│  ┌──────────────────┐                     │            │
│  │ SQLite (vault.db)│ <── Argon2id/DEK ───┘            │
│  │ (Ciphertext only)│                                  │
│  └──────────────────┘                                  │
└────────────────────────────────────────────────────────┘
          │ (httpx client: verify=True, trust_env=False)
          ▼
[Upstream LLM Providers: OpenAI / Anthropic / Custom Gateway]
```

### 關鍵技術特性與約束
1. **密鑰安全體系**：
   - DEK (Data Encryption Key) 僅在記憶體解鎖態保存（`UNLOCKED["dek"]`），鎖定即清除。
   - KEK 經由 Argon2id (Time=3, Mem=64MB, Parallelism=4) 衍生自管理員主密碼，落庫僅存密文。
   - Proxy Token 僅存儲 SHA-256 哈希值，驗證使用常數時間比對（Constant-time comparison），防止時序攻擊。
2. **防偽造與防中間人攻擊**：
   - 雙層中間件攔截：`origin_guard`（防 CSRF/DNS Rebinding）與 `proxy_guard`（權限與狀態檢查）。
   - 所有上游請求強制 `verify=True, trust_env=False`，阻斷本機惡意 Proxy 劫持與 MITM。
3. **高並發安全**：
   - 核心路由與 Key 選擇受 `asyncio.Lock` 保護，已在 50+ 並發壓力下驗證無競爭態衝突。

---

## 2. 測試套件執行與覆蓋現狀 (Test Execution Baseline)

專案現有測試覆蓋率極高，涵蓋單元、集成、並發與端到端。

| 測試類別 | 包含測試模組 (Test Files) | 案例數 | 狀態 | 核心驗證點 |
|---|---|:---:|:---:|---|
| **核心安全與金鑰管理** | `test_security_tls_verify.py`, `test_upstream_tls_verify.py`, `test_csp_header.py`, `test_service_tokens.py`, `test_agent_token.py`, `test_revocation.py` | 42 | ✅ PASS | TLS 強制校驗、Token 簽發與吊銷、CSRF/CSP 標頭、M2M 隔離 |
| **代理引擎與路由** | `test_proxy.py`, `test_route_policy.py`, `test_cross_provider_fallback.py`, `test_model_alias_fallback.py`, `test_cred_routing.py` | 58 | ✅ PASS | 模型別名映射 (gpt-4→gpt-4o)、流式 SSE 穿透、跨廠商 Fallover |
| **金鑰池與健康調度** | `test_keypool.py`, `test_health.py`, `test_health_scheduler.py`, `test_retry.py` | 40 | ✅ PASS | 熔斷冷卻 (Cooldown)、重試指數退避 (Backoff+Jitter)、心跳探活 |
| **並發與容量穩定性** | `test_concurrency.py`, `test_perf_sla.py` | 10 | ✅ PASS | 50+ 並發協程無競爭死鎖、Fail-fast 回歸驗證 |
| **監控度量與觀測** | `test_metrics.py`, `test_metrics_history.py`, `test_events.py`, `test_trends_export.py` | 38 | ✅ PASS | 指標計數、Token 消耗統計、SSE 事件日誌、趨勢報表導出 |
| **前端 SPA 綁定** | `test_frontend_wiring.py` | 35 | ✅ PASS | API 端點綁定檢查、CSRF Header 注入、SPA 靜態路由 |
| **其他擴展能力** | `test_agent_scan*.py`, `test_webdav_backup.py`, `test_multi_user.py` 等 | 70+ | ✅ PASS | Agent 連接狀態探測、WebDAV 備份、多用戶權限隔離 |
| **合計總覽** | **共 42 個測試模組** | **295+** | **高覆蓋** | **基線健康度良好** |

---

## 3. 模組風險打分矩陣 (Risk Matrix Scoring Algorithm)

依據本智能體風險評估模型：
- **發生概率 (Likelihood, L)** = $	ext{Avg}(Tc, Cs, Hd)$ (技術複雜度、變更範圍、歷史缺陷密度)
- **業務影響度 (Impact, I)** = $	ext{Avg}(Bc, Ue)$ (業務核心度、用戶覆蓋範圍)
- **風險評分 (Risk Score, RS)** = $L 	imes I$

| 模組名稱 | 技術複雜度 (Tc) | 變更範圍 (Cs) | 歷史缺陷 (Hd) | 業務核心 (Bc) | 用戶覆蓋 (Ue) | L (概率) | I (影響) | **RS 分值** | 風險等級 |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **Proxy Engine & Timeout (超時與調度)** | 5 | 4 | 4 | 5 | 5 | 4.33 | 5.00 | **21.65** | 🔴 **High** |
| **Vault & Crypto (金鑰解密與儲存)** | 4 | 3 | 2 | 5 | 5 | 3.00 | 5.00 | **15.00** | 🔴 **High** |
| **Smart Router & Fallover (故障轉移)** | 4 | 4 | 3 | 4 | 4 | 3.67 | 4.00 | **14.68** | 🔴 **High** |
| **Health Scheduler (後台探活)** | 3 | 2 | 3 | 3 | 4 | 2.67 | 3.50 | **9.35** | 🟡 **Medium** |
| **Metrics & Activity Log (度量日誌)** | 2 | 2 | 2 | 3 | 4 | 2.00 | 3.50 | **7.00** | 🟡 **Medium** |
| **WebDAV & Backup (備份還原)** | 3 | 2 | 2 | 3 | 2 | 2.33 | 2.50 | **5.83** | 🟢 **Low** |
| **SPA Frontend (前端展示)** | 2 | 2 | 2 | 2 | 4 | 2.00 | 3.00 | **6.00** | 🟢 **Low** |

---

## 4. 關鍵品質痛點與 5-Why 根因分析 (Root Cause Analysis)

### 痛點：上游慢或多節點失效引發之「90s 級聯 Hang」與超時假死

```text
問題現象：客戶端 (IDE / Agent) 在上游模型異常時發生 60s~90s 長時間等待，最終出現 Client Timeout
  ↓ (Why 1: 為什麼客戶端會等待近 90 秒才收到回應？)
原因：Proxy 模組針對上游配置了 PROXY_TIMEOUT=30s，重試次數 PROXY_MAX_ATTEMPTS=3，且缺乏全域 Deadline 熔斷。
  ↓ (Why 2: 為什麼單一請求會連續耗盡 3 次超時？)
原因：重試機制只計算了單次 attempt 超時，未在請求入口綁定全生命週期 Deadline。
  ↓ (Why 3: 為什麼當初沒有將全域 Deadline 作為硬性約束？)
原因：初期架構設計只考慮了單次 upstream 超時的 retry 補償，將總超時交給了客戶端自然斷開。
  ↓ (Why 4: 為什麼測試套件中沒有提早暴露 90s 超時？)
原因：早期單元測試均使用 httpx.MockTransport 即時回應（0ms 延遲），缺乏負載仿真與真實慢響應延遲合約測試。
  ↓ (Why 5: 為什麼缺乏延遲 SLA 與慢響應約束機制？)
根因(機制與設計)：缺乏 L3/L4 性能 SLA 門禁與對端異常時的 Fail-fast 規範，重試預算未與超時預算進行動態扣減。
```

### 改善措施已落地情況與後續建議：
1. **已落地措施**：
   - 引入 `PROXY_TOTAL_DEADLINE = 60.0s`（已配置於 `server/config.py`），當累計耗時抵達閾值直接返回 `504 Gateway Timeout`。
   - 新增 `tests/test_perf_sla.py`，加入延遲合約驗證與 warm-path 延遲 smoke 測試。
2. **待強化項目 (P1)**：
   - 在 `server/proxy/engine.py` 每次重試迴圈前，動態計算剩餘可用超時時間：`remaining_time = deadline - now()`，若 `remaining_time < 2.0s` 應立即 Fail-fast 返回 504/502，不再發起下一次無望的 upstream 請求。

---

## 5. RACI 職責分配與流程規範 (Governance Matrix)

| 階段 / 環節 | 研發工程師 (Dev) | 產品經理 (PM) | QA 負責人 (QA Lead) | 智能測試 Agent (Test Agent) |
|---|:---:|:---:|:---:|:---:|
| **需求解析與 PRD 審查** | C | **A** | C | **R** (可測性評估) |
| **金鑰與加解密變更** | **R** | I | **A** | **R** (安全性掃描與滲透測試) |
| **代理重試與超時策略** | **R** | C | **A** | **R** (SLA 邊界驗證) |
| **測試套件維護與執行** | C | I | **A** | **R** (自動化排程與回歸) |
| **發版品質門禁比對** | C | C | **A** (審批通過) | **R** (輸出門禁評分) |
| **線上故障 5-Why 複盤** | **R** (修復) | C | **A** (防禦機制驗收) | **R** (生成根因拓撲與回歸集) |

---

## 6. 品質門禁評定與發布決策 (Quality Gate Evaluation)

### 門禁判定指標 (Gate Rules)
- **冒煙與單元測試通過率**: 100% (當前全部通過) -> 🟢 **GREEN**
- **S1/S2 阻塞性缺陷**: 0 個 -> 🟢 **GREEN**
- **安全性與 TLS 憑證校驗**: 強制 `verify=True, trust_env=False` 100% 覆蓋 -> 🟢 **GREEN**
- **性能 SLA 邊界控制**: 已設置 60s Total Deadline，但動態預算扣減仍在過渡階段 -> 🟡 **YELLOW**
- **端到端多節點容災**: OpenAI/Anthropic 探活機制有效，自訂網關仍依賴主動調度 -> 🟡 **YELLOW**

### 🎯 最終發布結論：【YELLOW 附條件放行】
本系統核心金鑰管理、加密安全性、並發數據一致性及路由策略表現優秀。建議在生產部署前落實以下 3 點：
1. **動態超時預算**：確保每次發起 upstream 請求的 timeout 取 `min(PROXY_TIMEOUT, remaining_deadline)`。
2. **自動化健康探活頻率**：針對不穩定 upstream 網關，將 `HEALTH_CHECK_INTERVAL` 調降至 15s 以加速故障自愈。
3. **CI 整合**：將 `make test` 與 `pytest tests/test_perf_sla.py` 加入 GitHub Actions CI 流水線，防止後續代碼變更引入性能回退。

---
*報告產出：Smart Quality & Test Automation Agent (ID: 732672)*

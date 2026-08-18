# 📌 KeyRelay（鑰驛）開發進度與里程碑追蹤

> **最後更新時間**：2026-08-18  
> **目前版本**：v0.1.0-alpha (MVP 核心跑通)  
> **服務狀態**：🟢 運行中 (http://127.0.0.1:8765)

---

## 🚀 里程碑總覽 (Milestones Overview)

- [x] **階段一：專案架構與安全規範制定**
  - [x] 確立零外部依賴、零遙測、僅監聽 `127.0.0.1` 原則
  - [x] 配置 `.gitignore` 隔離敏感資料目錄 (`data/`, `*.enc`, `.venv/`)
  - [x] 撰寫專案規範與架構說明文檔 (`README.md`)

- [x] **階段二：核心模組實現 (MVP)**
  - [x] **虛擬環境建置**：Python 3.14 (`.venv`) 依賴就緒 (`fastapi`, `uvicorn`, `httpx`, `cryptography`, `keyring` 等)
  - [x] **加密安全模組 (`keyrelay/crypto.py`)**：
    - AES-256-GCM 96-bit Nonce 信封加密
    - 系統級 macOS Keychain 主金鑰安全存取與自動生成
  - [x] **效能評測引擎 (`keyrelay/benchmark.py`)**：
    - 精準計算 TTFT (首字延遲, ms) 與 TPS (每秒生成 Token 數)
    - 支援串流解析與異常處理
  - [x] **轉發代理與 Web 儀表板 (`keyrelay/server.py`)**：
    - `/v1/chat/completions` OpenAI 兼容轉發端點
    - 非同步 SSE (Server-Sent Events) 串流直通
    - 429 限流 / 5xx 伺服器異常自動故障轉移 (Failover) 機制
    - 本地 Web 管理介面與頂部效能診斷功能表

- [ ] **階段三：功能深化與配置持久化 (進行中)**
  - [ ] **密鑰持久化存儲**：將加密後之 API Key 存入本地 SQLite 或 `vault.enc`
  - [ ] **設定檔聯動**：動態讀取並解析 `~/.workbuddy/models.json` 模型清單
  - [ ] **Web 儀表板增強**：新增 Key 增刪查改（GUI 直接輸入、加密落盤）
  - [ ] **終端互動功能表 (`keyrelay/cli.py`)**：提供基於 `questionary` 的 CLI 選單
  - [ ] **多供應商適配**：支援 Anthropic Messages API、DeepSeek 及本地 Ollama/vLLM

---

## 🔍 已驗證之測試結果 (Verification Log)

| 測試項目 | 測試命令 / 方式 | 預期結果 | 實際狀態 |
| :--- | :--- | :--- | :---: |
| **依賴安裝** | `pip install ...` | 無版本衝突 | ✅ 通過 |
| **服務啟動** | `python -m keyrelay.server` | 成功綁定 `127.0.0.1:8765` | ✅ 通過 |
| **安全隔離** | 檢查監聽位址 | 僅本機回環 (127.0.0.1) 存取 | ✅ 通過 |
| **Web 儀表板** | 瀏覽器開啟 `http://127.0.0.1:8765` | 顯示功能表與即時評測視窗 | ✅ 通過 |

---

## 📋 下一步待辦事項 (Next Action Items)

1. **實作 SQLite / 本地加密保險庫 (`keyrelay/vault.py`)**：
   - 封裝密鑰資料庫，支援以 AES-256-GCM 存取 API Keys。
2. **在 Web 介面增加「新增/管理 Key」表單**：
   - 讓使用者無需修改代碼，直接透過本機網頁添加各供應商的 API Key。
3. **增加配置檔自動同步 (`models.json`)**：
   - 將本機評測工具與現有模型的端點進行自動雙向綁定。

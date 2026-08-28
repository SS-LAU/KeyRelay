# KeyRelay · 介面設計方案（Cobalt Vault 2.0）

> 設計師：UI Designer ｜ 模式：Operate（營運型工具，可用性与慣例優先於表達）
> 狀態：高保真互動原型 `keyrelay-ui-prototype.html` 已完成，本文件為設計系統與決策紀錄。
> 本次為「既有世界之繼承與昇華」——保留 KeyRelay 原有的 Cobalt Vault 視覺靈魂（深黑底＋青色訊號＋電路紋理），專注於可用性、密度、狀態質量與無障礙的躍進，不做破壞性 redesign。

---

## 一、設計哲學

KeyRelay 是一個 **security-critical** 的 API 金鑰中繼／保險庫。用家（admin / viewer / service）每天進來只做三件事：

1. **中繼現在還在跑嗎？**（Gateway 狀態）
2. **有咩要我處理？**（風險分流）
3. **發生咗咩變化？**（指標與事件）

所以設計的第一視口（first viewport）必須直接回答這三條問題，而唔係擺一個「大數字＋青色光暈」嘅通用 dashboard。整體基調：**沉穩、精準、可信**——信任嚟自冷靜嘅秩序，唔係嚟自 glow。

三大原則：
- **慣例優先**：用大眾熟悉嘅 admin 佈局（左 rail ＋ 頂欄 + 內容區），降低學習成本。
- **誠實優先**：冇真數據源就顯空狀態並解釋缺咗咩，絕對唔擺模擬數值（延續 KeyRelay「唔信口述，對返真·code」哲學）。
- **狀態優先**：hover / focus / loading / empty / error 全部到位，數據位一律 `tabular-nums`。

---

## 二、色彩系統（Restrained 策略：中性底 + 單一青色訊號）

| Token | 值（Midnight） | 值（Daylight） | 角色 |
|---|---|---|---|
| `--bg` | `#060a12` | `#eef2f7` | 最底背景 |
| `--bg-2` | `#0a111c` | `#e4eaf1` | App 外框 |
| `--panel` | `#0e1726` | `#ffffff` | 卡片／面板 |
| `--panel-2/3` | `#13202f` / `#172838` | `#f4f7fb` / `#eaeff6` | 層次遞進 |
| `--line` | `#1d2c3e` | `#d4dde8` | 基礎分隔線 |
| `--line-2` | `#2a3e54` | `#c2cede` | 強分隔線 |
| `--txt` | `#dce8f1` | `#10202f` | 主文字 |
| `--txt-2` | `#9bb1c4` | `#3c4f62` | 次文字 |
| `--txt-3` | `#6f8597` | `#51677a` | 微標籤（已驗證 ≥4.5:1） |
| `--signal` | `#2fe3c4` | `#0fae93` | **唯一主訊號色**（青） |
| `--signal-2` | `#15b89c` | `#0c8e78` | 訊號漸層深端 |
| `--ok` | `#46dca0` | `#149e6b` | 健康／成功 |
| `--warn` | `#f5b13d` | `#b9791a` | 警告／將到期 |
| `--danger` | `#ff5470` | `#d62f4c` | 停用／失敗／高風險 |
| `--info` | `#5aa9ff` | `#2f7fe0` | 低風險／提示 |
| `--cipher` | `#ff5ca8` | `#d6237f` | 密鑰／明文（洋紅） |

**顏色承諾**：色塊擁有整片區域（如訊號色只落於 brand mark、active 導航、關鍵指標），唔係散落嘅裝飾點。深淺由「用家喺咩場景用」決定——深夜機房 / 明亮筆電，故雙主題皆一等公民。

---

## 三、字體系統

- **Sans（介面與標題）**：`-apple-system, "PingFang TC", "Noto Sans TC", Roboto…` —— 系統棧，零外部依賴，繁中以 PingFang TC 優先。
- **Mono（數據／程式碼／ID）**：`ui-monospace, "SF Mono", "JetBrains Mono"…` —— 只用於真·數據、密鑰、路徑，**唔做「技術感」裝飾**。
- **尺度**：11 / 12.5 / 14 / 15 / 18 / 22 / 28 / 36px；字重 400–700；標題 tracking −0.01em。
- **數據位**：所有數字欄位 `font-variant-numeric: tabular-nums`，對齊清晰。

---

## 四、間距與圓角（4px 基準）

`--s1..s9 = 4 / 8 / 12 / 16 / 20 / 24 / 32 / 48 / 64px`。
標題上方留白 > 下方留白（section 間距 `--s7`，標題至內容 `--s4`）。
圓角：面板 `--r-lg:12px`、控件 `--r:7px`、pill `99px`。

**密度開關**（頂欄）：`comfortable` 與 `compact` 切換 `--row-y` 與 `--card-pad`，長列表用家可一鍵加密集，唔使另開設定。

---

## 五、組件目錄

| 組件 | 說明 | 狀態覆蓋 |
|---|---|---|
| 左 rail 導航 | brand + 7 區（營運/觀測/系統）+ 用戶身份；active 有訊號底＋左標 | hover / active / focus |
| 頂欄 | 標題＋麵包屑、Gateway 狀態 pill、搜尋、密度、晝夜、刷新、鎖定 | — |
| Gateway 狀態條 | 三態 LED（運作/降級/停用）＋ 憑證數/供應商/加密/同步 | ok / deg / down |
| 分流面板（Triage） | 風險項 with 嚴重度點（high/med/low）＋「處理 →」跳轉 | hover / flash |
| KPI 卡 | 成功率 / p95 / 失敗率 / token，數值 `tabular-nums` | — |
| 長條圖 | 延遲 p50/p95/p99、失敗分類，顏色編碼 | ok/warn/danger/info |
| 資料表 | 憑證健康、代理、供應商、用戶；sticky 表頭、hover 行高亮 | hover / flash |
| 健康字形 | 自繪 SVG 點＋文字（唔用 emoji） | ok/deg/down |
| 空狀態 | 誠實說明缺咗咩 endpoint，並標註 live 後自動填充 | — |
| 模態框 | 檢視明文（警示勿截圖）、復原碼 | open/close |
| Toast | 操作回饋 | show/hide |
| 開關 / 分段鈕 / chip | 設定與篩選 | on/off |

**圖標**：全自繪 SVG sprite（stroke 1.7–1.8，`currentColor`），統一語言；**唔用 emoji 做 icon**，唔用系統 display 字型做標題。

---

## 六、佈局系統

```
┌──────────┬───────────────────────────────────────┐
│ 左 rail  │ 頂欄：標題 │ Gateway pill │ 搜尋 │ 控件  │
│ brand    ├───────────────────────────────────────┤
│ nav×7    │ 內容區（scroll）                        │
│ user     │  Gateway 條 → Triage → KPI → 圖表      │
│          │  → 憑證表 → 空狀態（事件）              │
└──────────┴───────────────────────────────────────┘
```
- 最大內容寬 `1180px` 居中；響應式斷點 1024 / 860px。
- ≤860px：左 rail 轉為抽屜（hamburger + scrim），符合手機慣例。

---

## 七、無障礙（WCAG AA）

- 對比：正文 / placeholder ≥4.5:1，大字 ≥3:1（已驗證兩主題 tertiary 文字）。
- 鍵盤：`:focus-visible` 訊號色雙環；導航、按鈕、表格行均可 Tab；`Esc` 關模態。
- 觸控：互動目標 ≥30px（密度緊湊仍 ≥28px）。
- 瀏覽器表面：自訂 `::selection`、scrollbar、caret、focus ring，唔留預設。
- 動效：`prefers-reduced-motion` 友好（本原型動效皆狀態表達，非裝飾入場）。

---

## 八、對應既有設計盲點的升級（來自 DASHBOARD_DESIGN_SPEC 第 4 節）

| # | 盲點 | 2.0 解法 |
|---|------|---------|
| 1 | 事件時間線源 | `/api/events` **已存在**（`main.py:1360`，支援 `type`/`key_id`/`provider` 過濾、有界返回）→ 最近事件面板直接接 live；空狀態只留畀未開鎖（503）/ 無 scope（403），唔係「endpoint 缺失」 |
| 2 | Gateway 只係 bool | 改**三態** LED：運作中 / 降級 / 停用 |
| 3 | 風險項冇閉環 | Triage「處理 →」跳轉受影響憑證並 flash 高亮（完成/暫緩留 server 持久化） |
| 4 | 到期太粗 | 到期分 `ok / soon(30d) / now(已過)` 三色梯度 |
| 6 | 無「需關注」旗標 | Triage 直接由 derived 嚴重度生成 |
| 7 | viewer 資料外洩 | 設計上區分 admin 全局 vs viewer 自有（RBAC 空間預留） |
| 9 | 預算可視化缺失 | 指標頁加預算用量卡（真數可接 `/api/budget`） |
| 11 | 刷新模型未定 | 頂欄刷新掣＋spin＋toast「上次更新時間」 |
| 12 | 鍵盤導航 | focus ring + 跳轉 focus 管理 |

---

## 九、與既有程式碼的對接（誠實聲明）

原型數據為**合成但標註**（頂欄 `演示原型 · 數據為合成，非 live`）。接 live 時（⚠️ 已按 `../docs/testing/API對接核對報告.md` 對照真·route 修正）：
- Gateway 條 ← `/api/health`（`proxy_ready`、per-key health、三態；`main.py:809`）
- KPI / 圖表 ← `/api/metrics`（snapshot：`success_rate` 0–1 float、`latency_ms.{p50,p95,p99}` ms、`failures_by_category`、`tokens.total`；已內嵌 `budget`；`main.py:844`）
- Triage（將到期）← `/api/dashboard`（讀 `expiring` 欄位，`stats_expiring(30)`；`main.py:804`）＋ derived attention
- 最近事件 ← `/api/events` **已存在**（`main.py:1360`，支援 `type`/`key_id`/`provider`/`limit`/`offset`；只喺未開鎖/無 scope 時顯空狀態）
- 憑證 ← `/api/vault`（**非** `/api/keys`；`main.py:885`，後端已有 `POST/PUT/PATCH/DELETE /api/vault/{cid}` 增刪改）
- 代理 ← `/api/agents`（`main.py:1225`）
- 供應商 ← `/api/providers/pricing-catalog`（`main.py:927`）
- 用戶 ← `/api/users`（`main.py:516`）
- 預算 ← `/api/budget`（**已存在**，非「未來可接」；`main.py:853`）

**鉴权提醒**：`/api/health`·`/api/metrics`·`/api/dashboard`·`/api/budget` 用 scope-gated Dependency（`health:read` 等），非純 login；`/api/events`·`/api/vault` 用 session JWT（`_auth`）。前端必須帶 `localStorage['kr_session_token']` 作 Bearer 並確認 token 含對應 scope。

本方案唔替換現有 `static/index.html` 程式邏輯，而是提供**設計系統與介面方向**；落實時由前端按本 token 與組件規格重構 `styles.css` 與視圖。

---

## 十、下一步建議

1. 確認雙主題（Midnight / Daylight）與密度開關是否保留。
2. 補 `/api/events` 後接入「最近事件」時間序。
3. 憑證「新增／編輯」完整表單（現原型只做只讀預覽＋跳轉）。
4. 由 `impeccable-documenter` 將本世界錄入 `DESIGN.md`（新世界收尾要求）。

# KeyRelay「代理管理」模塊 — 技術設計（計劃/架構）

> 狀態：規劃中（未落手寫 code）
> 範疇：dashboard 嘅「代理管理」模塊 — 管理「邊啲 coding agent / IDE 連住 KeyRelay」+ 狀態監控（手動新增為主）+ 第二階段自動掃描 + 第二階段一鍵寫配置
> 依據：PRD-API-Dashboard.md（§3 1.8 IDE 連接狀態 / §4 安全紅線 / §5 非目標）+ 2026-08-14 決策（自動掃描只讀無風險；改 config 前 preview + 確認 + 備份；UI 比截圖精簡）
> 對齊狀態：本文件已跟 PRD 收 — 自動掃描降 Phase 2、tool 名用 OpenCode（非 Cursor）、瀏覽器擷取擴展唔入本模塊（PRD §5 ❌，Phase 3.3 可選）。

---

## 1. 背景與定位

**先釐清兩個易混詞**（KeyRelay 現有 code 已用咗呢兩個字，唔可以撞）：

| 詞 | 係乜 | KeyRelay 現狀 |
|---|---|---|
| **provider**（上游 LLM） | OpenAI / Anthropic / Gemini 呢類 | `db.py` 已有 `provider` 欄，`proxy/provider.py` 有 adapter |
| **agent**（下游 coding 工具） | Codex CLI / Claude Code / OpenCode 呢類 **KeyRelay 嘅客戶端** | **全無** — 本模塊新建 |

KeyRelay 本身 = 本地中間人 gateway：agent 將自己嘅 API base URL 指去 `http://127.0.0.1:18317/v1` + 用 proxy token，KeyRelay 幫佢管真·key、計額度、做分流。**代理管理模塊管嘅係「下游 agent 有冇連好、狀態點」**，唔係管上游 provider。

> ⚠️ **Port 修正**：決策文寫 `127.0.0.1:8317`，但 `server/config.py:12` 實際 `PORT = 18317`。全份設計用 **18317**。

---

## 2. 核心概念

- **Agent 實體**：一條已登記嘅 coding tool（手動加 或 掃描發現）。含 type / 指向 KeyRelay 嘅 api_base / 用邊個 proxy token / 配置檔路徑。
- **掃描（scan）**：只讀探測已知安裝位置，`stat()` / `os.path.exists()`，**絕不寫入**。
- **連接狀態（status）**：agent 有冇真·打過 KeyRelay。靠 request 打上嚟時帶嘅 token/agent 標籤推斷（見 §6）。
- **寫配置（Phase 2）**：將 agent 嘅 config 改成指向 KeyRelay。必須 preview + 用家確認 + 備份原件。

---

## 3. DB Schema（新增 `agents` 表）

```sql
CREATE TABLE agents (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,                 -- 顯示名，如 "Codex CLI"
    type          TEXT NOT NULL,                 -- codex | claude_code | opencode | custom
    api_base_url  TEXT NOT NULL DEFAULT 'http://127.0.0.1:18317/v1',
    proxy_token_ref TEXT,                        -- 用邊個 KeyRelay proxy token（對應 vault_meta.proxy_token_hash / 未來 per-agent token）
    config_path   TEXT,                          -- agent 配置檔絕對路徑（Phase 2 寫入用），如 ~/.codex/config.json
    credential_id INTEGER,                       -- 可選：綁定一條 KeyRelay credential 做 per-agent 額度追蹤
    status        TEXT NOT NULL DEFAULT 'pending', -- pending | detected | configured | connected | error
    last_seen     TEXT,                          -- 最近一次真·request 時間（ISO）
    detected_at   TEXT,                          -- 掃描發現時間
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX idx_agents_type ON agents(type);
CREATE INDEX idx_agents_status ON agents(status);
```

**掃描目標（只讀探測，寫死喺 const，唔落地）**：

| type | 探測路徑 | 判定 |
|---|---|---|
| codex | `~/.codex/`（或 `$HOME/.codex`） | 資料夾存在 = 已裝 |
| claude_code | `~/.claude/` | 資料夾存在 = 已裝 |
| opencode | `~/.config/opencode/`（跨平台一致） | 資料夾存在 = 已裝（實際路徑待 Phase 2 實裝 `expanduser` 確認） |
| custom | 用家手填 config_path | — |

---

## 4. API 契約（加喺 `server/main.py`，全部過 JWT + Origin guard）

```
GET  /api/agents                  → 列出所有 agent（含 status / last_seen）
POST /api/agents                  → 手動新增 {name, type, api_base_url?, proxy_token_ref?, config_path?, credential_id?}
GET  /api/agents/{id}            → 單條詳情
PATCH /api/agents/{id}           → 改 metadata（如改 proxy_token_ref / credential_id）
DELETE /api/agents/{id}          → 刪除登記（唔會動 agent 自己個 config）
GET  /api/agents/{id}/status     → 連接健康：last_seen + 近 N 分鐘 request 數（由 metrics 推）
# Phase 2 才加：
GET  /api/agents/scan            → 只讀掃描，回傳偵測到嘅 agent [{type, name, config_path, detected:true}]，唔寫任何嘢（PRD 2.5）
POST /api/agents/{id}/write-config   → 寫 agent config 指向 KeyRelay（需 confirm + 備份）
```

所有回應走 KeyRelay 現有 JSON 風格（唔用 emoji、tabular 數據原樣返）。

---

## 5. 掃描安全模型（關鍵，按你決策）

**掃描階段（只讀，零風險）**
- 只做 `os.path.exists()` / `os.stat()` 喺上表已知路徑。
- 唔 `open()` 讀內容、唔跟 symlink 出 home、唔碰其他路徑。
- 任何路徑異常（權限拒絕 / 唔存在）靜默跳過，返 `detected:false`。

**寫配置階段（Phase 2，高風險 → 三重保護）**
1. **Preview**：先用 `GET` 返「將會改邊個檔、改成乜（diff）」，UI 顯示俾用家。
2. **Confirm**：用家按「確認寫入」先 `POST`，冇確認唔落手。
3. **Backup**：寫之前 `cp config.json config.json.bak-<timestamp>`，成功先算；失敗復原。

> 安全結論：掃描本體（只讀）完全無風險；唯一要守嘅係「改檔前備份 + 確認」。同你決策文一致。

---

## 6. 與現有 KeyRelay 銜接（必讀，有 2 個 gap）

| 現有資產 | 點用 | Gap |
|---|---|---|
| `vault_meta.proxy_token_hash` | agent 連 KeyRelay 用嘅 token | 現時**得 1 個 global token**；要做 per-agent 監控，建議 Phase 2 起 per-agent token |
| `/api/metrics` `by_key` / `by_provider` | 推「邊個 agent 最近打過」 | 現時 request **冇帶 agent 標籤** → 暫時只能證明「有 request 打落 KeyRelay」，證唔到「係邊個 agent」。Phase 1 用 `proxy_token_ref` 粗分；Phase 2 加 request header `X-KeyRelay-Agent` 做精確歸屬 |
| `config.py: PORT=18317` + `EXPECTED_ORIGIN` | dashboard 同源 guard | 無 gap，照用 |
| `db.py` credentials | per-agent 額度（你決策文「額度監控 ✅」） | agent 綁 `credential_id` 即可複用現有 `/api/budget` 邏輯 |

**Phase 1 連接狀態嘅現實**：因 request 未帶 agent 標籤，Phase 1 嘅 `connected` 狀態 = 「該 agent 用嘅 token/key 近 N 分鐘有 request」。**精確 per-agent 歸屬留 Phase 2**（加 header）。

---

## 7. Phase 1 / Phase 2 拆分

### Phase 1（本輪核心，對齊 PRD 1.8 IDE 連接狀態；手動新增為主，自動掃描留 Phase 2）
1. `agents` 表 + CRUD API（手動新增為主）
2. 連接狀態監控（粗分：用 token/key 近 N 分鐘有 request → connected；否則 configured/pending）
3. dashboard「代理管理」模塊 UI：列表 + 手動新增表單 + 狀態徽章 + 誠實空狀態（0 agent 時教學「點將 agent 指向 18317」）
4. 額度監控：agent 綁 credential 後複用 `/api/budget`
5. 健康檢查：每 30s 由 dashboard 拉 `/api/agents/{id}/status`（KeyRelay 本身已經有 health 探活）
6. 日誌：預設關，開關喺設定

> Phase 1 **唔做自動掃描**（PRD 將自動掃描放 Phase 2.5）。Phase 1 只靠手動新增 + 狀態燈。自動掃描（只讀探測）留 Phase 2。
> Phase 1 **唔做**：改寫 agent config（Phase 2）、自動掃描（Phase 2）、瀏覽器擷取擴展（PRD §5 ❌ 非目標，Phase 3.3 可選）、路由策略、Fallback、上游代理、Cloudflare Tunnel、遙測。呢啲全 ❌/⚠️/第二階段。

### Phase 2（後續）
- 一鍵寫配置（backup + preview diff + confirm）
- per-agent proxy token（精確歸屬 + 獨立額度）
- request 加 `X-KeyRelay-Agent` header → 精確連接狀態
- 路由策略（負載均衡 / 填滿優先）、Fallback 模型（虛擬→真實）
- 上游代理（可選，VPN/代理出去）

---

## 8. 風險與開放問題

- 🔴 **request 冇 agent 標籤** → Phase 1 連接狀態只能粗分，要用家接受「connected = token 有活動」呢個近似。
- 🟠 **per-agent token 未建** → Phase 1 用 global token 跑，監控粒度粗；是否 Phase 1 就起 per-agent token 定 Phase 2 才做，待你定。
- 🟠 **OpenCode 探測路徑** → 用 `~/.config/opencode/` 探測（跨平台一致）；實際路徑待 Phase 2 實裝時用 `os.path.expanduser` 實測確認，避免寫死錯路徑。
- 🟡 **寫配置嘅 diff 格式** → Phase 2 要定「preview 顯示乜」嘅標準（JSON patch vs 整檔覆寫）。
- 🟡 **server 反覆被環境 kill** → background process 跨 turn 唔活；呢點同模塊無關，但影響你 demo，要另找穩定起 server 方法。

---

## 9. UI 模塊草圖（放 dashboard 嘅「代理管理」tab）

```
┌─ 代理管理 ─────────────────────────────────────┐
│ [+ 手動新增]  [掃描 (Phase 2)]                   │
│                                                  │
│ 狀態: ●已連 2  ○已配置 1  ○待處理 0              │
│ ┌────────────────────────────────────────────┐  │
│ │ Codex CLI      codex      ●connected       │  │
│ │   指向 127.0.0.1:18317/v1 · token: global  │  │
│ │   近 5 分鐘 request: 14 · 額度: 62%         │  │
│ ├────────────────────────────────────────────┤  │
│ │ Claude Code    claude_code ○configured     │  │
│ │   未偵測到活動（手動登記，未證實連線）     │  │
│ └────────────────────────────────────────────┘  │
│                                                  │
│ 空狀態（0 agent）:                               │
│  「尚未連接任何 agent。將你嘅 coding tool        │
│    API base 設為 http://127.0.0.1:18317/v1       │
│   即可由 KeyRelay 代管 key。[掃描] 自動探測」    │
└──────────────────────────────────────────────────┘
```

設計原則（延續 impeccable craft-floor）：全狀態有 UI、誠實空狀態、授權 SVG icon（唔用 emoji）、零假數據、演示數據要明標 banner。

# Phase 2 後段 — per-agent token + X-KeyRelay-Agent 歸因（Scope Preview）

> ⚠️ 呢份係 **scope preview，未落手**。等用家確認兩個關鍵決策先寫 code。
> vault.db 已備份：`data/vault.db.bak-20260814-145502`

## 1. 現狀（實·讀 code 確認）
- **認證**：`main.py:43` `proxy_guard` middleware 對 `/v1/*` 收 `Authorization: Bearer` 或 `x-api-key`，驗 **單一 global `proxy_token_hash`**（`engine.verify_proxy_token` 返 bool）。家下 Codex/Claude/OpenCode 全部共用同一條 token → KeyRelay 分唔到邊個 agent 叫嘅。
- **轉發點**：`proxy/routes.py` `/v1/chat/completions` + `/v1/messages` → `engine.handle(provider, body)` → `engine.py:306` `cl.post(path, headers=headers, json=body)`（stream 路徑 `engine.py:444` 同理）。`X-KeyRelay-Agent` 喺呢度 inject 最啱。
- **agents 表**（`db.py:73`）：有 `credential_id`，**無 per-agent token**。`main.py:450` 有 comment 明寫「per-agent 歸因留 Phase 2 加 X-KeyRelay-Agent header」。
- **token 生成**：`crypto.gen_proxy_token()` 現成（32-byte CSPRNG + sha256 hash，plaintext 只顯一次），直接 reuse。

## 2. 目標
每個 agent 有**自己條 token**；KeyRelay 解析 token → agent_id，將流量歸因到該 agent，並喺轉發上遊 LLM 時注入 `X-KeyRelay-Agent` header。

## 3. 關鍵決策（要你拍板，影響 scope 大小）
- **決策 A — token 範圍**：
  - A1（推薦，歸因專用）：per-agent token 只做**身份識別/歸因**，上遊 key 仍由 vault pool/router 選。符合「歸因」原意，範圍細、風險低。
  - A2（綁定 credential）：per-agent token 同時鎖死該 agent 只可以用佢 own `credential_id` 嘅 key（隔離更強，但要改 key 選擇邏輯，範圍大）。
- **決策 B — `X-KeyRelay-Agent` header 值格式**：
  - B1（推薦）：agent **name**（人類可讀，例 `"Claude CLI"`）
  - B2：agent **id**（例 `"agent-2"`，stable、唔受改名影響）

## 4. 具體改動（基於 A1 + B1 設計）
### `server/db.py`
- `init_db()`：`agents` 表加 `token_hash TEXT`（idempotent `_add_col`）。
- 新增：
  - `rotate_agent_token(aid) -> (plaintext, hash)`：用 `crypto.gen_proxy_token()`，update `token_hash`。（plaintext 只返一次）
  - `get_agent_token_hash(aid)`
  - `clear_agent_token(aid)`：set NULL（revoke）。
  - `resolve_agent_token(plaintext) -> Optional[aid]`：sha256(plaintext) 對 `token_hash` 比對（constant-time + in-memory map 快取，rotate/revoke 時刷新；fallback DB scan）。

### `server/main.py`
- `proxy_guard`（L43）：token 先試 global `verify_proxy_token`；唔中再 `resolve_agent_token` → 設 `request.state.agent_id`（global 命中則 `agent_id=None`，保留舊 admin/fallback 行為）。
- 新增 endpoints（註冊喺 `/api/agents/{aid}` 相關之前無衝突，皆為 `{aid}` 下 literal 子路徑）：
  - `POST /api/agents/{aid}/token` → rotate，返 `{proxy_token: plaintext}`（只顯一次）
  - `DELETE /api/agents/{aid}/token` → revoke（清 hash + 清快取）
  - `GET /api/agents/{aid}/token/status` → `{exists: bool}`（唔漏 plaintext）

### `server/proxy/routes.py`
- `chat_completions` / `messages`：將 `request.state.agent_id` 傳入 `engine.handle(..., agent_id=...)` / `handle_stream(..., agent_id=...)`。

### `server/proxy/engine.py`
- `handle` / `handle_stream` 加 `agent_id: Optional[int]=None` 參數；喺 `serialize_request` 後、`cl.post/cl.stream` 前：
  ```python
  if agent_id is not None:
      ag = db.get_agent(agent_id)
      headers["X-KeyRelay-Agent"] = ag["name"]   # 強制 overwrite，唔受 client 自帶值影響
  ```
  （非 stream + stream 兩條路徑都要加）

### `server/proxy/activitylog.py`（optional，建議做）
- `log()` 加 `agent_id` 欄，歸因記落 activity log（dashboard 將來可按 agent 睇用量）。

### `crypto.py`
- **唔使改**，`gen_proxy_token()` 直接 reuse。

## 5. 安全紅線（必守）
1. **只存 hash**（sha256），plaintext 絕不落碟 —— 沿用 `proxy_token_hash` micro-contract #1。
2. **plaintext 只顯一次**（rotate 時返，之後 DB 只有 hash）。
3. **revoke 即時生效**：DELETE 清 hash + 清 in-memory map，唔好等重啟。
4. **`X-KeyRelay-Agent` 強制 overwrite** —— 唔可以信 client 自帶嘅 header（防 spoof 歸因）。
5. per-agent token 等同 proxy 訪問憑證，loopback-only 限制已由 `proxy_guard` 保障。

## 6. 驗證計劃
- 新 test `tests/test_agent_token.py`：rotate 返 plaintext+存 hash；resolve 映射 token→aid；錯 token→401；DELETE revoke 後 resolve 失敗；上游 inject header（mock httpx 斷言 `X-KeyRelay-Agent` 有值、且蓋過 client 自帶值）。
- 跑 `keyrelay-verify` skill：git 狀態 → grep backend/frontend → pytest（目標 ≥123 passed）→ JS check。
- 手動：建 agent → rotate token → 用該 token call `/v1/messages` → 斷言返到嘢 + mock 上遊收到 `X-KeyRelay-Agent`。

## 7. 範圍外（今次唔做）
- per-agent usage metrics dashboard（activitylog 先記 agent_id，UI 後加）
- A2 嘅 credential 綁定隔離（除非你揀 A2）
- token 過期 / 自動 rotate 排程

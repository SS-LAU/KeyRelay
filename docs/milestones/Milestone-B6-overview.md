# Milestone B6 — Config Generator 概覽

> 完成日期：2026-08-12｜風險域：Config Generator（token 唔預設顯示 / reveal once / Rotate）
> 測試：新增 `tests/test_config.py` 5 項，全 suite **67 PASS**（舊 62 + 新 5），零回退。

## 範圍（有守嘅）
- 只做 Config Generator：產生 OpenAI-compatible / Claude Code 客戶端設定。
- **唔擴 scope**：冇改 retry / selection / health / logging 邏輯，冇加新 provider。

## 核心安全契約
服務端只存 Proxy Token 嘅 SHA-256 hash、冇 plaintext（crypto `gen_proxy_token` 註解）：
plaintext token 只可以喺 ①setup 回應 ②rotate 回應 ③前端 reveal 瞬態記憶體 出現。
所以 config 嘅真實 token **永遠唔可以**落碟、唔落 log、唔入預設 API response。

## 改動清單
### 新增 `server/configgen.py`
- `proxy_base_url(host, port)` → `http://127.0.0.1:18317/v1`
- `build_client_config(base_url, provider)` → **masked** config（token 位 = `<YOUR_PROXY_TOKEN>` placeholder），永遠唔嵌真實 token
- `build_client_config_with_token(base_url, token, provider)` → reveal-once 路徑，token 只經參數傳入、唔落碟／唔落 log
- `mask_token(config_text, token)` → token 替換成 placeholder（copy 後清 DOM 前最後一重保險）
- `has_token_shape(text)` → 偵測 64-hex / `sk-...` / `sk-ant-...` 形態

### 改 `server/main.py`
- `GET /api/proxy-config`：後端層永遠返 **masked** config（`revealed: false`），絕唔漏 plaintext；`provider` 支援 `openai-compatible` / `claude-code`

### 前端（`static/`）
- `index.html`：settings 加「客戶端設定（Config Generator）」卡（Proxy 地址 / Token 狀態 / 客戶端類型 select / 空白 readonly textarea / 複製設定 / 輪換 Token）
- `app.js`：`loadProxyConfig()`（切 settings 時 load 狀態）、`copyClientConfig()`（reveal-once：rotate→記憶體組裝→copy→4 秒後清 DOM、token 用後即棄）、`rotateProxyTokenOnly()`
- `styles.css`：`.pc-row` / `.sel` / `.cfg-box` / `.flash` 樣式

## 驗收對應（spec B6）
| spec 要求 | 落實 |
|---|---|
| token 唔預設顯示 | 預設 API 返 masked；前端 textarea 預設空白；只有 hash 前綴顯示 |
| reveal once / copy 後清 DOM | rotate→記憶體組裝→copy→`setTimeout` 4 秒清空 textarea + `token=null` |
| Rotate 掣 | `POST /api/proxy-token/rotate`，舊 config 即刻失效 |
| `test_config.py::test_token_not_plaintext` | ✅ 單元 + API 雙重驗證 |

## 下一步
- **真實 Claude Code E2E Gate（Milestone B Exit Gate）**：尚未做。要實際用 Claude Code → `http://127.0.0.1:18317/v1` → KeyRelay → Anthropic，驗 Key#1=🟠 RATE_LIMITED / Key#2=🟢 HEALTHY、lock→503→unlock→PROXY_READY 全鏈跑通。
- Milestone C：C1 Metrics / C2 Google·Custom adapter / C3 Dashboard。

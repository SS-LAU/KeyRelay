# KeyRelay

## 技術stack
- Python/FastAPI backend (`server/main.py`, `server/config.py`, `server/db.py`, `server/crypto.py`)
- SQLite 持久化（單檔 `data/vault.db`，非 memory store）
- FastAPI lifespan 管理 background loops
- `proxy_guard` + `origin_guard` 兩個 middleware（順序重要）
- 靜態 SPA：`static/index.html`（真 app，所有邏輯喺 inline `<script>`；三套主題 github/daylight/cobalt）。`static/app.js` 死碼已刪（2026-08-28，git 歷史可取回）

## 關鍵約定
- DEK 只存 memory（`UNLOCKED["dek"]`），lock 即清走
- JWT 只認身份，不解密；secret 要用 DEK  decrypt
- origin_guard 豁免：`_PREAUTH_PATHS` + valid service token + valid human JWT
- 所有上游 httpx client 必須 `verify=True, trust_env=False`（防 MITM + 防機上 proxy 攔截）
- `_bearer_token()` 接受 `Authorization: Bearer` 或 `X-Session-Token`
- 密鑰管理：KEK（Argon2id）wrap DEK，DEK  encrypt secrets/pricing_json

## 開發工作流
- 跑 tests：`pytest`
- JS 語法查：`node --check`
- push 前務必：`pytest` + `node --check`
- DB schema migration：`_add_col()` idempotent 加 column，唔使 ALTER TABLE 手寫
- 唔好寫中文到 .md 檔（UTF-8 safe 用 Python script 寫）

## 已知陷阱
- `Write` 工具唔跟進 append；改已有檔用 `Edit`
- FastAPI `Depends`  Once `_auth` 過，DEK 先至有；write_snapshot 要自己 import `server.db`
- `test_dashboard_frontend_calls_api_endpoints` 之前硬編 `/Users/sum/WorkBuddy/... 路徑，搬 repo 後要修
- `proxy_guard` 放行 M2M service token 同 human JWT 後，底下嘅 `_auth` 仍然驗 service token → 正確
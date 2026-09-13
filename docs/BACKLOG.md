# KeyRelay 真·Backlog（已校正，2026-09-04）

> 來源：`docs/PRD.md` §9 + 對 `static/index.html` 真碼核對。只列**真正未完成**。
> 過期策略文：`deliverables/product-strategy/*`（已標「已過期」）。

## 已核對事實
- UI 係 **live 模式**（`USE_DEMO=false`，演示 banner 自動隱藏），唔係假數據。
- `預算監控` / `代理管理` / `最近事件`（/api/events）/ `餘額`（/api/balances）全部接真 API 並已 render。

---

## ✅ P0 — 已完成（2026-09-04）
### B2 · 價格比較前端頁
- **證據**：backend `/api/price-compare` 有（Phase 3.1）；i18n 全準備好（`priceHint` / `priceQ` / `thModel` / `thIn1K` / `thOut1K` / `thUsd` / `thProviders` / `thContext` / `thLatency`）。
- **做咗**：`static/index.html` 加 nav「價格比較」+ `#view-price`（prompt/completion tokens 輸入 + 比較掣）+ `loadPriceCompare()` 接 `/api/price-compare`，表格按 est_cost 升序、最平 model 標 `最平` badge、顯示 fastest proxy；空狀態 + demo 模式 + 錯誤處理齊。
- **驗收**：開 dashboard → 價格比較 → 改 tokens 點「比較」→ 出成本排序表。

---

## P1 — 規格 polish（非阻斷）
### B1 · 預算 gauge 型態  ✅ 已實作（原描述過時）
- **證據**：`DASHBOARD_DESIGN_SPEC.md` #9 要「budget gauge」。
- **核對結果（2026-09-05）**：原句「只係 table + 用量 bar，唔係 arc gauge」係**過時**——
  - `renderBudgetArc(pct,color)`（`static/index.html:2183`）係真 SVG arc gauge：`stroke-dasharray` + `stroke-dashoffset` + `transform="rotate(-90)"` + 中間 % 文字。
  - 已喺 `renderBudget()` 每一列用上（`:2214`：bar + `%` + arc gauge 並排）。
  - `renderBudget()` 喺 `load()` 嘅 DEMO（`:2947`）同 live（`:2981`）分支都有 call。
  - 色階：超額 `--danger` / ≥80% `--key` / 正常 `--signal`（`:2204-2206`）；空狀態（`:2198`）齊。
- **狀態**：✅ 當 done。
### B5 · Gateway 三態 / 到期分桶 / viewer 縮範圍  ✅ 已實作（今輪補完 #2 per-provider readiness）
- **核對結果（對真碼，2026-09-05）**：呢條 ticket 原本寫「三樣都未做」，實為**過時**——
  - **#4 到期分桶：早已完成**。`bucketExpiry()`（`static/index.html:2103`）分 expired(<0d) / 7d(≤7) / 30d(≤30) / ok；`expCell()`（`:2113`）按桶上三級色階（`--danger` / `--warn` / `--key`）；`buildTriage()`（`:1521-1526`）按桶計數並產生 triage 項（expired/7d = high、30d = med）。
  - **#2 三態主體：早已完成**。`renderGateway()` 計 `operational / degraded / down`；`.kpi.ok` / `.kpi.degraded` / `.kpi.alert` CSS（`:287-292`）有色階。
  - **#7 viewer 縮範圍：由 #3d 完成**（後端 owner-scoping）。
  - **真正 gap：#2 後半「+ per-provider readiness」**——grep `per-provider` / `prov-ready` 全篇 0 命中。
- **今輪做咗（#2 per-provider readiness）**：
  - 後端 `server/main.py`：`_gateway_state()`（三態，後端做 source of truth）+ `_provider_readiness()`（每 provider 獨立三態 + `levels` 分佈 + `unhealthy` 名單，最嚴重行先）；`/api/health` 新增 `gateway_state` + `providers` 兩欄。
  - 前端 `static/index.html`：KPI 卡後加 `#prov-strip` / `#prov-chips` strip；`.prov-chip.operational|degraded|down` 三態 CSS；`provReadiness()` / `renderProviders()`（優先食後端 `providers`，DEMO / 舊後端 fallback 本地計同一套定義）；`renderGateway()` 優先食後端 `gateway_state`；i18n 加 `provReadiness/provOp/provDeg/provDown`（zh + en）。
- **狀態定義（前後端同一套）**：`down` = proxy 未就緒（vault locked / pool 空 / 無 token）或 provider 無任何 healthy key；`degraded` = 有 healthy 亦有非 healthy；`operational` = 全部 healthy。
- **測試**：`tests/test_gateway_readiness.py`（14 個：三態 unit + readiness unit + `/api/health` 整合）+ `tests/test_frontend_wiring.py` 加 5 個（strip wiring / 三態 CSS / 前端食後端欄位）。full suite **323 passed**。
- **踩坑筆記**：TestClient 入 `with` 會跑 lifespan startup，當中 `refresh_pool()` 由 DB 重載 pool，**會清走測試手動 `POOL.load()` 嘅 key**（`proxy_ready` 因而變 False）→ 整合測試要喺入咗 context **之後**先 load pool。

### #3d · viewer owner-scoping 後端授權（/api/metrics 等）  ← #7 後端半（前端已 done）  ✅ 已實作
- **證據**（對真碼）：
  - `server/main.py:859` `/api/metrics` → `engine.proxy_metrics()` → `metrics.snapshot()`，返全 pool 聚合；`by_key` 按 key_id 分但**無 owner 過濾**。
  - `server/main.py:868` `/api/budget` → `_budget.tracker.state()` 全局。
  - `server/main.py:890` `/api/balances` → `db.get_balances()` **無 owner 參數**；`server/main.py:911` `/api/balances/by-key/{key_id}` 只用 `metrics:read`，**無 `_owns()` 檢查**（viewer 可查任意 key）。
  - `server/main.py:1578` `/api/metrics/history` → `get_metrics_history()`，每行 `by_key_json` 全局。
  - 授權面：`db.py:1324` `READONLY_SCOPES` 含 `metrics:read`/`metrics:write`/`budget:read` → **viewer 可 call 上述全部端點**，直接見晒所有 key 數據（前端 `#7` 隱 admin 控制純屬裝飾，後端漏咗＝安全漏洞）。
  - 可重用原語：`db.list_creds(dek, q, viewer_id=, is_admin=)`（`db.py:915`，viewer 時 `WHERE owner_id=? OR owner_id IS NULL`）→ 攞 owned key id set；per-key 端點已用 `_owns()`（`main.py:916`）。
- **問題**：viewer 經 API 直接攞到全量 metrics / budget / balances / history，繞過前端隱藏。
- **預期行為**：`role=="viewer"` 時上述端點只返自己 owner（及 `owner_id IS NULL`）嘅 key；`admin` 返全部（保持現狀）。
- **建議做法**：
  1. 加 helper：`owned_ids = {c["id"] for c in db.list_creds(dek, viewer_id=uid, is_admin=is_admin)}`（或更輕嘅 `SELECT id ... WHERE owner_id=? OR owner_id IS NULL`）。
  2. `/api/metrics`：filter `snap["by_key"]` 只留 `str(id) in owned_ids`；**重計** total_requests/success/failure/tokens/cost_usd 只用 owned；`by_provider` 只聚合 owned keys。**例外**：`latency_ms`/histogram 係全局 `_latencies` 名單聚合、無 per-key 維度 → 建議 viewer 保留全局 latency（低敏感度）或 deferred（要 per-key latency 追蹤先可以精確切）。empty owned → 返零值結構（勿 500）。
  3. `/api/budget`：filter `tracker.state()` by `key_id in owned_ids`。
  4. `/api/balances`：`get_balances()` 加 owner 過濾參數（或 post-filter by owned_ids）；`/api/balances/by-key/{key_id}` 加 `_owns(cid, uid, role)` 檢查（401/404 當冇權）。
  5. `/api/metrics/history`：`get_metrics_history()` 加 `owner_ids` 參數，每行 parse `by_key_json` 後 filter + 重計 row 總數。
- **相依**：#7 前端（done）。等價於把 #7 嘅授權落到後端。
- **驗收**：viewer token → `/api/metrics` 嘅 `by_key` 只含自己 key、`/api/budget` 只自己、`/api/alances/by-key/<他人>` 被拒；admin token → 不變（全量）。補 pytest（server/tests）模擬 viewer vs admin。
- **狀態**：✅ 已實作（`server/main.py` · `server/db.py` · `server/proxy/metrics.py`）+ 5 個 pytest 全過（`tests/test_viewer_scoping.py`）；viewer 只見自己 key，admin/service 唔受影響。implement 筆記：metrics `by_key` 加 per-key `provider/prompt/completion/requests_with_tokens`（`.get` 兼容 running-server 舊 key）；history `by_key` 係 list 格式（`[{"key":...}]`）過濾。

### #3e · 修復 B2/主題 commit 遺留嘅 3 個 frontend-wiring 測試失敗  [P1 · 回歸] ✅ 已修復
- **修復證據**（對真碼，2026-09-05）：
  1. `test_theme_toggle_button_exists_and_wired`：測試已改查 `id="theme-toggle"`（同 HTML 一致），功能正常。
  2. `test_cred_modal_uses_hidden_attribute`：測試已改用 regex `id="cred-modal"[^>]*\shidden\b`，兼容 `data-page-node-id` 插入；`hidden` 屬性仍在。
  3. `test_all_selector_ids_resolve`：`$('#gw-keys')` orphaned 死碼已清（`git grep gw-keys` 歸零），`test_all_selector_ids_resolve` 通過。
- **驗收**：`pytest tests/test_frontend_wiring.py` → **31 passed**（含 B5 新增 5 個）；`git grep gw-keys` 歸零。
- **狀態**：✅ 已修復（之前 session 完成，BACKLOG 同步更新）。

### #3f · Per-key endpoint override + 供應商下拉 + DEK Keychain auto-unseal  [P1 · bug]  ✅ 已實作
- **實戰病徵**：自訂 gateway key（hcnsec / NVIDIA NIM / intern-ai 等 Anthropic 兼容站）打 `/v1/messages`
  永遠返 upstream **403 "Request not allowed"**；重啟後 auto-unseal 失效（要重新輸入密碼）。
- **根因（對真碼，2026-09-06）**：
  1. `engine.make_client(provider)` 淨按 provider 揀 `config.OPENAI/ANTHROPIC_BASE_URL`，
     **完全忽略 key 自己嘅 `endpoint_base_url`** → 請求靜默打去 `api.anthropic.com`，
     攞住「唔屬於佢」嘅 key 自然被拒。同一 bug 影響 `keypool.probe_all()`（探活都打錯站）。
  2. 憑證 modal **冇供應商欄**——provider 只能由 discover 推斷，自訂站成日判錯 provider
     → adapter 揀錯 → 連 endpoint 都唔會用。
  3. 多用戶 migrate 後，`login` 存嘅 KEK 係「主密碼 + vault salt」派生嘅 **vault 級 KEK**，
     對唔上 per-user 加密嘅 DEK → `auto_unlock()` 嘅 KEK 派生路徑**永遠 InvalidTag**。
- **做咗**：
  - `server/proxy/engine.py`：`make_client(provider, endpoint_base_url="")` —— key endpoint 優先
    （`.strip().rstrip("/")`），空先 fallback config 預設；`handle()` / `handle_stream()` 兩條路徑
    都用 `getattr(key, "endpoint_base_url", "")` 傳落去。
  - `server/proxy/keypool.py`：`probe_all()` 探活改用 `k.endpoint_base_url or config.HEALTH_CHECK_BASE_URLS[...]`。
  - `static/index.html`：憑證 modal 加「供應商」下拉 `#c-provider`（openai / anthropic / google / custom）；
    `editVaultCred` / `cloneVaultCred` 回填、`saveCred` / `testCred` 讀值、draft autosave 包埋；i18n `lblProvider`（zh + en）。
  - `server/db.py`：`save_dek_to_keychain` / `load_dek_from_keychain` / `remove_dek_from_keychain`
    （獨立 service 名 `com.keyrelay.dek`，唔覆寫舊 KEK 條目）；`auto_unlock()` 改 **DEK 直存優先、
    KEK 派生 fallback**（向下相容單密碼 vault）。
  - `server/main.py`：`/api/setup` + `/api/login` 存 DEK；`/api/lock` 連 DEK 一齊清。
- **測試**：`tests/test_perkey_endpoint.py`（**22 個**）——make_client 三態（自訂 / 尾斜線 / 空白 fallback）
  + 傳輸加固（`trust_env=False`）、`handle()` 真係傳 key endpoint、無 endpoint 傳空串、
  `probe_all()` 用 key endpoint、前端下拉四條接線（modal / 回填 / 讀值 / draft / i18n）、
  DEK Keychain round-trip + 獨立 service + 失敗靜默降級 + auto_unlock 優先序 + KEK fallback + 錯 KEK 返 None、
  API 層「setup→lock 清 DEK」/「login 寫 DEK」。
- **驗收**：`pytest` 全綠 **384 passed**（含新增 22 個）。
- **踩坑**：測試唔可以直接 call 真 `security` CLI（會寫入用家 macOS Keychain）→ 用 `_FakeSecurity`
  monkeypatch `db.subprocess.run`；`httpx` 會幫 `base_url` 補尾斜線，斷言要 `rstrip("/")`。
- **狀態**：✅ 已實作（正式標，2026-09-07）。

### #3g · 編輯 key 靜默清空 models（HC-CC-24 變死 key）  [P1 · bug]  ✅ 已實作
- **實戰病徵**：用家話「HC-CC-24 模型名補咗 auto」，DB 查詢仍然 `models=[]`
  → router 揀唔中（router.py 只認 `"auto"` 通配符 / 精確名 / alias）→ 條 key 永遠唔會被用，UI 唔報錯。
- **根因（對真碼，2026-09-07）**：
  1. `editVaultCred()` 回填 name/provider/cat/tags/secret/expiry/endpoint，**獨漏 model 下拉**
     → modal 嘅 `#cred-model-select` 得 placeholder（`openCredModal` 每行都 reset）。
  2. `saveCred()` 係 `const models = model ? [model] : []` → 未揀即寫空陣列
     → **任何一次「淨改名 / 改分類」嘅編輯都會靜默清空條 key 嘅 model 清單**（資料遺失，無提示）。
  3. 自訂 gateway key 未跑 discovery 時，下拉**冇任何可揀嘅 model**（連 `auto` 都冇）
     → 用家根本無辦法手動設 model。
- **做咗（`static/index.html`）**：
  - `openCredModal()`：reset 時加 `auto` 通配選項，並清 `dataset.orig`（防新增 key 錯帶上一條嘅 models）。
  - `editVaultCred()`：由 `k.models` 回填下拉並設 `dataset.orig`（去重：已有 auto 就唔重複加）。
  - `saveCred()`：`models = model ? [model] : _origModels` —— 未揀新 model 保留原有清單。
  - `testCred()`：discovery 後嘅下拉同樣加 `auto` 選項。
  - i18n 加 `optAuto`（zh + en）。
- **測試**：`tests/test_frontend_wiring.py` 加 4 個（edit 回填 k.models / saveCred fallback 非 `[]` /
  openCredModal 清 orig / model 下拉有 auto + 雙語 i18n）；`node --check` inline JS 通過。
- **驗收**：`pytest` 全綠 **388 passed**（含新增 4 個）；`tests/test_frontend_wiring.py` 35 passed。
- **【假設-需驗證】**：HC-CC-24 實際值要由用家喺 UI 再設一次 `auto`（修好後下拉會有），
  或直接經 `PUT /api/vault/7` 寫 `{"models":["auto"]}`；我冇 session token，代唔到。
  **已驗證（2026-09-07）**：用家喺 UI 設 `auto` → 測試 HTTP 200（14 models / 12.6s）→ 儲存 →
  DB `models=["auto"]` ✅；連打 4 次 `/v1/messages` 見 `key_id` 6→7→6→7 輪換，即 HC-CC-24 由死 key 復活。
- **配套（同一輪）：`PROXY_TOTAL_DEADLINE` 35s → 60s**
  - **點解**：實戰 upstream（自訂 gateway）latency 實測 **4.7 / 6.6 / 6.9 / 14.1s**。
    35s 之下，第一次 attempt 食滿 `PROXY_TIMEOUT=30s` 就只剩 5s，
    failover 第二次 attempt 未跑完就畀 deadline cut → **假 504**（明明 retry 救到）。
    60s ＝ `PROXY_TIMEOUT × 2`，保住兩次 full attempt，同時仍然遠低於 30×3=90s 災難。
  - **改咗**：`server/config.py`（默認 60）；同步文件 `README.md` / `docs/PRD.md`（SLA + 非功能需求）
    / `docs/testing/API_TESTING_PLAN.md` / `tests/perf/chat_completions.js`（degrade 閾值 40s→65s）。
  - **測試**：`tests/test_perf_sla.py` 加 `test_total_deadline_allows_two_full_attempts`
    —— 守住不變式 `PROXY_TIMEOUT×2 ≤ deadline < PROXY_TIMEOUT×MAX_ATTEMPTS`（兩邊都唔可以越界）。
  - **驗收**：`pytest` 全綠 **389 passed**。⚠️ running server 要 restart 先食到新默認值。
- **狀態**：✅ 已實作（2026-09-07）。

### #3h · 測試污染用家 macOS Keychain（auto-unseal 被餵錯 DEK）  [P0 · bug]  ✅ 已實作
- **實戰病徵**：重啟 server 後 `/v1/models` / `/v1/messages` 全部 **503 "vault locked or proxy not ready"**，
  但 Keychain 入面 `com.keyrelay.dek` 條目明明存在、人手 `security find-generic-password -w` 亦讀到。
  表面似「auto-unseal 壞咗」，實為 **DEK 內容錯**。
- **根因（對真碼，2026-09-07）**：
  1. `#3f` 起 `/api/setup` + `/api/login` 會 call `db.save_dek_to_keychain()`（寫**真** Keychain）。
  2. tests 入面有幾十個測試行 setup/login（conftest `client` fixture、e2e、授權測試…），
     全部用**臨時 DB 嘅測試 DEK** → 跑一次 full suite 就**覆寫用家真 Keychain 條目**。
  3. 重啟 → `lifespan` 嘅 `auto_unlock()` 讀到測試 DEK → `refresh_pool()` 解唔開真憑證
     → vault 顯示 UNLOCKED 但 pool 空 → `/v1/*` 一律 503。
  4. 舊碼**冇對 DEK 驗貨**，錯 DEK 會一路留喺 Keychain，每次重啟都中。
- **做咗**：
  - `tests/conftest.py`：加 autouse `_no_real_keychain` —— 凡 `subprocess.run(["security", ...])`
    一律 raise `FileNotFoundError`（db 三個 keychain function 本身就 catch 並優雅降級 → 當冇 Keychain）。
    **刻意唔用 `monkeypatch` fixture**：autouse fixture 一 request monkeypatch 就改咗 teardown 順序，
    令 monkeypatch undo 排喺 `_reset` 之後 → `test_agent_token` 嘅 `POOL=_StubPool` 未還原
    → `engine.lock()` 撞 `AttributeError`（實測 2 errors）。改為手動 setattr + try/finally 還原。
  - `server/db.py`：加 `seal_canary(dek)`（用 DEK 加密 canary 落 `vault_meta.dek_canary`）
    + `verify_dek(dek)`（解 canary；舊 vault 冇 canary 就解第一條 credential；都冇 → 當通過）。
  - `server/main.py` `lifespan`：auto-unseal **加驗貨** —— `db.verify_dek(dek)` 解唔開即當冇 DEK，
    print 警告並 `remove_dek_from_keychain()` + `remove_kek_from_keychain()` 清走垃圾條目，
    vault 保持 LOCKED（唔再出現「UNLOCKED 但載唔到 pool」嘅假狀態）。
  - `server/main.py`：`/api/setup` + `/api/login` 寫入 DEK 時同步 `db.seal_canary(dek)`。
- **踩坑（重要）**：第一版驗貨用 `db.list_creds(dek)` —— **根本係 no-op**：
  `list_creds` 完全唔解密（食咗 `dek` 參數但冇用），錯 DEK 一樣唔 raise
  → 實測重啟後仍然 503。要有一個「只有正確 DEK 先解得開嘅值」先算驗到，即 canary。
- **測試**：`tests/test_perkey_endpoint.py` 加 3 個（`security` CLI 喺測試入面被擋 /
  canary round-trip + 錯 DEK 一定要 raise / 開機遇到錯 DEK → 保持 locked + 清條目
  + `UNLOCKED["dek"] is None`）。
- **自癒路徑**：清走垃圾條目後，用家**登入一次**即寫入正確 DEK + canary，之後重啟恢復 auto-unseal。
  **實測（2026-09-07）**：重啟 → 開機自動偵測殘留錯 DEK → `DEK：已自動清除 ✅`。
- **驗收**：`pytest` 全綠 **392 passed**；跑完 suite 再查 Keychain 條目唔會被改寫。
- **狀態**：✅ 已實作（2026-09-07）。

---

## P2 — 新功能
### B4 · WebDAV 加密備份  ✅ 已實作（默認關、用家自配）
- **原狀態**：未做（PRD：唔做雲端同步，備份由用家自配 WebDAV）。
- **威脅模型（設計前提）**：`db.export_backup()` 內含 `enc_dek` + `dek_nonce` + `salt`——即「加密資料 + 解鎖材料」成套。
  直接放第三方 WebDAV（Nextcloud / Synology / 公有雲）＝對方攞到 master password 就解到全部憑證。
  所以要**第二層加密**：獨立 passphrase → Argon2id → AES-256-GCM；**冇 passphrase 一律拒絕上傳**（寧可唔備份，都唔上傳未加密快照）。
- **做咗**：
  - `server/backup.py`（新）：加密容器 `{v,app,alg,kdf,kdf_params,salt,nonce,ct,created_at}`（`.krb`）+ WebDAV 傳輸（MKCOL / PUT / PROPFIND / GET / DELETE，用 httpx）+ `run_backup()` / `restore_from_remote()` / `_prune()`（保留最新 N 份）+ `backup_loop()` 排程。
  - `server/config.py`：`KEYRELAY_WEBDAV_BACKUP_ENABLED`（默認 0）/ `_URL` / `_USERNAME` / `_PASSWORD` / `_REMOTE_DIR` / `KEYRELAY_BACKUP_PASSPHRASE` / `KEYRELAY_WEBDAV_BACKUP_SCHEDULED`（默認 0）/ `_INTERVAL` / `KEYRELAY_WEBDAV_KEEP` / `_VERIFY_TLS`。
  - `server/main.py`：4 個 **admin-only** 端點 `GET /api/backup/webdav/status`、`POST /api/backup/webdav/run`、`GET /api/backup/webdav/list`、`POST /api/backup/webdav/restore`（**要 `confirm:true`**，因還原會清空全部憑證）；lifespan 排程（要 SCHEDULED=1）。
  - 重用 `crypto.derive_kek` / `aead_encrypt` / `aead_decrypt`，冇重新發明加密。
- **安全取捨**：備份含 enc_dek → 全部端點用 `_require_admin`（viewer / service token → 403）；status 只返 `has_passphrase` 之類布林，url 淨留 origin，絕唔漏 password / passphrase。
- **測試**：`tests/test_webdav_backup.py`（30 個）——加解密 round-trip、錯 passphrase、密文被改（GCM 認證失敗）、無 passphrase 拒絕、**容器唔洩漏明文 secret/nonce/憑證名**、status 唔漏密、MKCOL+PUT、PROPFIND 只收 `.krb` 且新嘅行先、path traversal 擋、prune 留最新 N、還原要 confirm、admin-only 授權、end-to-end「備份→清空→還原」。
- **【假設-需驗證】**：跟 `NOTIFY_*` 一樣做 **env 自配、未做 UI**（設定頁冇 WebDAV 卡片）。若要設定頁 UI（輸入 url/user/pass/passphrase 並加密存 `vault_meta`），要另開 ticket。
- **狀態**：✅ 已實作（默認關；要用家自己設 env 先生效）。
### B6 · Agent 自動掃描排程成熟度（Phase 2 部分）  ✅ 已實作
- **核對發現兩個真 bug（對真碼，2026-09-05）**：
  1. `GET /api/agents/scan-status` 用 `'_last_agent_scan' in dir()` —— `dir()` 無參數**淨列 local scope**，
     而 `_last_agent_scan` 係 module global → **恆 False → `last_scanned_at` 永遠返 0**（掃過都話未掃過）。
     實證：module global 有定義之下，`dir()` 一樣睇唔到 → 恆返 0。
  2. `_agent_scan_loop()` 失敗（`except: pass`）之後照 update `_last_agent_scan`
     → `last_scanned_at` 呃人：**掃描失敗當成功**。
- **做咗（`server/main.py`）**：
  - `run_agent_scan_guarded(source)`：包住 `run_agent_scan_once()`——`threading.Lock` 並發保護（拎唔到 → 返 `skipped`，唔會疊住掃）+ 如實記 `last_attempt_at` / `last_success_at` / `last_duration_ms` / `last_error` / `consecutive_failures` / `last_summary` / `last_scanned_by`。
  - `_next_scan_delay()`：連續失敗**指數退避**（上限 10 分鐘），成功即恢復正常 `AGENT_SCAN_INTERVAL`。
  - `_agent_scan_loop()`：改行 guarded；`_last_agent_scan` **只記成功時間**（`= last_success_at`），失敗唔再扮成功。
  - `/api/agents/scan`（手動）改行 guarded → **手動掃描都會 update scan-status**（舊碼手動掃唔會）。
  - `/api/agents/scan-status`：修好 bug，並加 `running` / `scanner_alive` / `last_attempt_at` / `last_duration_ms` / `last_error` / `consecutive_failures` / `next_delay` / `last_scanned_by` / `summary`。
- **測試**：`tests/test_agent_scan_scheduler.py`（9 個）——含兩條舊 bug 回歸測試、退避增長/封頂、成功重置退避、並發 skip、summary 計數、授權。
- **踩坑**：`AGENT_SCAN_ENABLED` 默認開，TestClient 一入 context（lifespan）排程就會**立即掃一次** → 測試要 `monkeypatch AGENT_SCAN_ENABLED=False` 先確定。
- **狀態**：✅ 已實作。

---

## 已做（刪出 backlog，避免重複排）
- ✅ B3 代理管理視圖：`loadAgents` + scan + per-agent token issue/revoke/status + 狀態監控，nav「代理管理」已接。
- ✅ #1 事件時間線：`/api/events` + `renderEvents` 已做。
- ✅ 預算 dashboard 接入（table 形式）。

---

### #3j · Config Generator 嘅 Claude Code 設定係壞嘅（`/v1/v1/messages` → 405）  [P1 · bug]  ✅ 已實作
- **發現途徑**：Milestone B Exit Gate（真實 Claude Code E2E），見 `docs/milestones/Milestone-B-exit-gate.md`。
- **病徵**：用家照 UI「客戶端設定」複製出嚟嘅 `ANTHROPIC_BASE_URL=http://127.0.0.1:18317/v1`
  → Anthropic SDK 再 append `/v1/messages` → `POST /v1/v1/messages` → **405 Method Not Allowed**
  → Claude Code 完全開唔到。
- **根因**：`configgen.proxy_base_url()` 係為 OpenAI-compatible 設計（要 `/v1`），
  claude-code 分支直接照抄，兩者語義唔同（Anthropic SDK 自己加 `/v1`）。
- **做咗**：加 `proxy_root_url()`（冇 `/v1`）+ `_normalize_base_url()`（claude-code 一律剝 `/v1`
  尾綴，用家手抄錯都救得返；openai-compatible 保留 `/v1`）；masked 同 reveal-once 兩條路徑都用。
- **測試**：`tests/test_config.py` 加 3 個（claude-code 唔帶 `/v1` / 剝走用家手抄嘅 `/v1` /
  openai 仍然要 `/v1`）。
- **驗收**：`pytest` 全綠 **395 passed**；實測 `claude -p` 經 KeyRelay 返 `KR-E2E-OK`。

---

### #3k · QA_ASSESSMENT_REPORT 三項門禁整改  [P1 · 質量門禁]  ✅ 已實作
- **來源**：`docs/testing/QA_ASSESSMENT_REPORT.md`（`TRC-QA-KEYRELAY-20260910-01`，門禁 YELLOW 附條件放行）。
- **報告三項建議 → 處理**：
  1. **動態超時預算（P1，真做）**：`server/proxy/engine.py` 加 `_compute_attempt_timeout(elapsed, deadline, base, buffer=2.0)`
     → 每次 attempt 嘅 upstream `timeout = min(PROXY_TIMEOUT, 剩餘 - 2s buffer)`；剩餘唔夠 buffer 就 **fail-fast 504，唔再發無望嘅 upstream call**。
     `handle()` 同 `handle_stream()` 兩條路徑都用：retry loop 開頭 check + `cl.post(..., timeout=...)` / `cl.stream(..., timeout=...)`。
     ⚠️ 順手改咗兩個測試 fake client（`_CapClient.post` / `_FakeStreamClient.stream`）要收 `**kwargs`——
     佢哋本嚟冇收 `timeout`，真 `httpx.AsyncClient` 收得，mock 唔收就 `TypeError` 被當 transport failure。
  2. **健康探活頻率（P1，做）**：`server/config.py` 個 `HEALTH_CHECK_INTERVAL` 默認 **30 → 15s**（env `KEYRELAY_HEALTH_CHECK_INTERVAL` 仍可覆寫），加速故障自愈。
  3. **CI 整合 perf SLA（已滿足，唔使加）**：查 `pytest.ini` → 無 `-m` 過濾、`testpaths=tests`；CI `api-test.yml` 跑 `pytest -q --cov=server`
     → `tests/test_perf_sla.py` **已經喺 functional job 全量跑**。加多一次 standalone 步係重複，冇做。
- **測試**：`tests/test_perf_sla.py` 加 3 個——`_compute_attempt_timeout` 單元（邊界值）、
  `test_dynamic_budget_failfast_before_attempt`（剩餘 < buffer → 第一輪 attempt 都唔發出就 504 + upstream call 數=0）、
  `test_health_check_interval_default_stricter`（≤15s）；`test_config_defaults` 修正為 15.0。
  ⚠️ MockTransport **唔模擬真 socket 超時**，所以「partial timeout 真係 cut 中途」冇法喺 in-process 測試證，靠 helper 單元 + fail-fast 門禁兩層 cover。
- **驗收**：`pytest` 全綠 **398 passed**（含新增 3 + 修正 1）；`node --check` 唔適用（呢輪冇改 JS）。
- **報告其他聲稱核對**：報告話「295+ 測試」——實際現時 **398**；報告話「已設 60s deadline」——即我哋 #3g 嗰次，一致 ✅。
- **狀態**：✅ 已實作（2026-09-10）。

---

### #3l · Milestone B 次要 bug 整改（validate 寫 discovered_models + /v1/models 列 auto）  [P2 · 質量]  ✅ 已實作
- **來源**：`docs/milestones/Milestone-B-exit-gate.md`「次要（未開 ticket）」兩項，+ 收 Milestone B Exit Gate（YELLOW→GREEN）。
- **做咗（B）**：`ValidateReq` 加 `cid`；`/api/vault/validate` 拉到 model 後，existing cid（編輯模式）順便寫
  `discovered_models`（`db.write_cred_discovered_models` 新 helper）→ 用家唔使撳第二次「偵測」。
  前端 edit modal（`openCredModal`）記低 `editId` → 「測試」掣傳 `cid`。
- **做咗（C）**：`router.get_available_models` 改兩 pass——`auto` 通配 key 貢獻「已知 universe」所有 model
  （無 concrete model 時退運 `MODEL_CAPABILITIES` 全目錄）→ Claude Code 靠 `/v1/models` 發現得返可用 model。
- **測試**：`tests/test_proxy.py` 加 3 個——validate 有 cid 寫 / 無 cid 唔寫（stdlib loopback mock upstream，
  唔使 respx）；`/v1/models` 含 auto key model；單孖 auto key 出全目錄。
- **驗收**：`pytest` 全綠 **401 passed**；Milestone B Exit Gate 翻 GREEN（可關）。
- **環境項（冇做）**：upstream hcnsec 部分 model 無 channel（`claude-3-7-sonnet-latest` 503 / `claude-sonnet-4-5` 502）→ 等 upstream 跟進。

---

## 開放問題（待拍板）
- **指紋開鎖（Touch ID）→ 唔做（2026-09-07 拍板）**：單人機、冇其他 user、restart 已經免密碼，
  四個位密碼已足夠。技術方案已記錄（A. WebAuthn PRF ／ B. macOS `SecAccessControlBiometryCurrentSet`），
  日後威脅模型變咗先做。**副作用**：`server/db.py` 兩條「讀取會彈 TouchID」嘅註解已證實係錯嘅
  （headless 直接讀到），已修正為「Keychain 只提供磁碟加密 + 已登入 session 級別保護」。
- price-compare 頁 UI 範圍（input 形式 / 結果表）
- WebDAV 備份：✅ 已做（B4，默認關、env 自配、第二層 AES-256-GCM 加密）。**設定頁 UI 未做**——見 B4【假設-需驗證】，要嘅話另開 ticket。
- viewer 縮範圍：前端 #7 ✅ + 後端 owner-scoping #3d ✅ 均已落實。
- 三份策略文歸檔方式

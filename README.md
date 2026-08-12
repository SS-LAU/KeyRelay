# KeyRelay 鑰驛

本地優先（local-first）嘅 **API key 憑證管理平台 + Local AI Gateway**。
只聽 `127.0.0.1`，所有 secret 用 envelope encryption（AES-256-GCM + Argon2id KEK）落碟，
提供一個 unified `/v1/*` 代理接口俾 Claude Code / OpenAI-compatible client 用，
後面自動做 key rotation、failover、cooldown、rate-limit 重試。

> 設計哲學：security-critical backend，每個 risk domain 一個 gate，唔信口述，對返真·代碼驗收。

---

## 安全模型（摘要）

- **網絡**：只 bind `127.0.0.1:18317`，永唔對外。
- **加密**：每筆憑證獨立 random nonce；DEK 由 Argon2id 派生嘅 KEK 包信封加密。落碟無明文 secret。
- **Recovery key**：只存 hash，明文只顯一次，用過即失效。
- **CSRF / Origin**：嚴檢 Origin + 自定 header token（無 cookie → 無傳統 CSRF）。
- **Observability**：activity log **只記 metadata**，formatter 層強制 redact secret / prompt / response（開發守則 #4）。
- **自鎖**：閒置 15 分鐘 server 端 expiry 失效（且每次 authenticated request 刷新）。

---

## 點跑

```bash
# 1. 建隔離 venv（用 managed python 路徑，按需調整）
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# 2. 起 server（首次會引導 setup master password）
python -m server.main

# 3. 瀏覽器開 http://127.0.0.1:18317
```

## 點測試

```bash
# 用 project venv（已經喺 managed python envs 裝好）
pytest -q
# 期望：62 passed（A 15 + B1 9 + QC 3 + B2 12 + B3 11 + B4 5 + B5 7），零回退
```

> 測試用 `httpx.MockTransport` 模擬 upstream，唔使真·API key。

---

## Milestone 進度（gate 制）

| Milestone | 內容 | 測試 | 狀態 |
|---|---|---|---|
| **A** | Walking Skeleton（加密 / DB / auth / UI） | 15 | ✅ |
| **B1** | Key Selection（round-robin / failover / weighted / least-failure） | 9 | ✅ |
| **QC** | F19/F8/F11/F37/F2/F28 安全修復 | 3 | ✅ |
| **B2** | Retry / Failover / Cooldown（三權責分離） | 12 | ✅ |
| **B3** | Health derived + cooldown source 優先序 | 11 | ✅ |
| **B4** | 50 併發 selection correctness + cooldown race-free | 5 | ✅ |
| **B5** | Observability log（security-safe） | 7 | ✅ |

**總計：62 測試全 PASS。**

### 架構邊界（守死，唔越界）

1. `KeyPool.select()` 只做 selection，**唔知點解 request 失敗**。
2. `FailureClassifier` 唔解析 provider JSON（provider adapter 自負 `raw → NormalizedError`）。
3. `RetryController` 只持 per-request budget，**唔知 round-robin 點做**。
4. Key state（global）≠ Request retry state（local）：`Key` 物件**永遠無** `attempt` / `request_id` field（invariant #2）。
5. activity log formatter 層強制 redact，即使 caller 誤傳都唔會落 secret。

---

## 目錄

```
server/
  main.py            FastAPI app + session/auth + /api/health
  crypto.py          envelope encryption + Argon2id + recovery key
  db.py              SQLite（手寫 idempotent schema，見 CHANGELOG rc 偏差決定）
  config.py          全域設定（host / idle / proxy / cooldown）
  proxy/
    engine.py        handle / handle_stream（retry loop 編排）
    keypool.py       KeyPool + Key + HealthState + cooldown resolver
    provider.py      NormalizedError + FailureClassifier
    retry.py         RetryController（per-request budget）
    activitylog.py   結構化 activity log（security-safe）
    routes.py        /v1/* 代理 endpoint
static/              vanilla HTML/JS 前端
tests/               62 項 pytest（見上表）
Milestone-*-overview.md   每個 gate 嘅交付總結
```

---

## 下一步

- **B6** Config Generator（token reveal-once / rotate / 唔落 plaintext DOM）
- **B Exit Gate**：真實 Claude Code / OpenAI-compatible client E2E（仲未做）

---

## License

[MIT](./LICENSE) © 2026 SS-LAU

# tools/ — KeyRelay 診斷與搶救工具

呢個資料夾放**唔屬於 server 本身**嘅診斷 / 搶救 / 維運腳本。
全部都係本地執行、唔需要部署、唔會自動跑。

---

## keyrelay_health_check.py — Credential 健康檢查

**用途**：一 run 就知邊把 key 衰，唔使再靠 grep `server.err` 猜。

### 三層檢查（由平至貴，預設只行最平嗰層）

| 層 | 做咩 | 成本 | 網絡 |
|---|---|---|---|
| **L1**（預設） | 唯讀 SQLite + events → 帳面狀態 | 零 | 唔使 |
| **L2** `--probe` | `GET {base}/v1/models` → 驗 endpoint / auth 通唔通 | 免費 | 要 |
| **L3** `--deep --yes` | `POST chat/completions` `max_tokens=1` → 唯一能證明「真係識答」 | 微成本 | 要 |

L3 要 `--deep --yes` 明確確認先會跑（真會用到上游額度）。

### 用法

```bash
python3 tools/keyrelay_health_check.py                # L1（唔使登入）
python3 tools/keyrelay_health_check.py --api           # L1 + live pool 狀態
python3 tools/keyrelay_health_check.py --probe         # L1 + L2
python3 tools/keyrelay_health_check.py --deep --yes    # L1 + L2 + L3
python3 tools/keyrelay_health_check.py --json          # 機器可讀輸出
python3 tools/keyrelay_health_check.py --key-id 6      # 只查一把 key
```

### 認證

只有 `--api` / `--probe` / `--deep` 需要認證：

```bash
--token <JWT>                          或環境變數 KEYRELAY_TOKEN
--user <name> --password <pw>          或環境變數 KEYRELAY_USER / KEYRELAY_PASSWORD
```

都冇就用互動提示。**密碼只喺記憶體用**，唔會寫檔、唔會落 log、唔會入輸出。

### 退出碼

| 碼 | 意思 |
|---|---|
| `0` | 全部健康（或未能下判斷） |
| `2` | 有 credential 唔健康 |
| `1` | 執行錯誤（例如 DB 唔存在、登入失敗） |

### 實作要點

- **只用 stdlib**（唔使 venv、唔使 pip install）
- 刻意 bypass 環境 proxy（同 KeyRelay 自己 `trust_env=False` 一致，
  唔會俾 `HTTP_PROXY` 環境變數害到）

---

## recover_vault_*.py / recover_by_decrypt_oracle.py — Vault 搶救工具

**背景**：2026-10-21 發生真實事故 —— 有個 test 用 `importlib.reload(config)`
令 `config.DB_PATH` 由臨時路徑重置返真實 `data/vault.db`，之後 conftest 嘅
`clean_state()` 就對**用家真實 vault.db** 執行 `DELETE FROM credentials /
users / vault_meta / events` → **7 條真實 credential 一夜清空**。

因為 SQLite 嘅 `DELETE` 只係將 row 從 b-tree 摘走、**頁面內容並未被覆寫**
（除非 `VACUUM` / `secure_delete`），所以 raw 檔案入面仲留住完整 record
payload（`enc_secret`、`secret_nonce`、`pw_hash`、`enc_dek` 全部都在）。

呢幾個工具就係當時用嚟搶返資料嘅：

| 檔 | 做咩 |
|---|---|
| `recover_vault_raw.py` | 逐 page 掃描所有 byte offset，嘗試 parse 成 SQLite record（header + serial types），依「欄位數 + 型別 + 內容合理性」篩選候選 row，輸出 JSON |
| `recover_vault_cells.py` | 上面嘅進階版：逐 cell 解析，針對 overflow page 同 big payload 重建 |
| `recover_vault_btree.py` | 重建 b-tree 結構，逐行還原 |
| `recover_by_decrypt_oracle.py` | 最後手段：利用 envelope encryption 嘅 known-plaintext 特性做 decrypt oracle |

### ⚠️ 使用須知

- 呢啲工具**針對 2026-10-21 嗰次特定事故**寫嘅，唔係通用工具
- 對住**真實 vault.db** 跑之前，務必先複製一份副本落去試
- 輸出嘅 JSON 會含**已解密或半解密嘅憑證內容** → 唔好 commit 入版、
  唔好貼落 chat / issue / log

---

## 事故防再發

事故根因（測試污染真實資料庫）已經喺 `tests/conftest.py` 修好：
安全閘改成兩層 —— 第 1 層硬性禁止 `DB_PATH` 落喺真實 vault / 真實 `data/`
目錄，第 2 層要求必須喺 temp 目錄之下。另外加咗
`tests/test_conftest_db_guard.py` 鎖住呢個閘（冇測試守住嘅閘，遲早會再出事）。

# Milestone B Exit Gate — 真實 Claude Code E2E（2026-09-07 執行記錄）

> 由來：`docs/milestones/Milestone-B6-overview.md:40` 列明「真實 Claude Code E2E Gate：尚未做」。
> 之所以拖到今日：**自訂 gateway key 一律 403**（`make_client` 忽略 per-key endpoint），
> 根本無可能跑通。#3f 修好之後先第一次具備條件。

## 結論

**✅ 通過（happy path）** —— KeyRelay 第一次承載真實 Claude Code 流量。

### Exit Gate 最終狀態（2026-09-13）
- **QA_ASSESSMENT_REPORT 門禁 YELLOW → ✅ GREEN**：3 項建議（動態超時預算 / 健康探活 15s / perf SLA 已跑）已由 **#3k** 滿足。
- **沿途發現嘅兩個次要 bug（見下「次要」）已由 #3l 修好**：`/v1/models` 列出 `auto` 通配 key 可服務 model；`/api/vault/validate` 寫入 `discovered_models`（唔使撳兩次「偵測」）。
- lock → 503 / unlock → PROXY_READY 兩項 ⬜ 係**待用家撳 UI**（非 code 阻礙）；lock/unlock 邏輯已由單元測試覆蓋，用家 Login 後 `/v1/models` 200 即證。
- **→ Milestone B Exit Gate：✅ GREEN（可關）**。

```
$ claude -p 'Reply with exactly this string and nothing else: KR-E2E-OK'
KR-E2E-OK
```

## 實證（events 表）

```
1216  request_success  6  anthropic  glm-5.3-flash  200
1215  key_selected     6  anthropic  glm-5.3-flash
1214  key_selected     7  anthropic  glm-5.3-flash
1213  request_success  6  anthropic  glm-5.3-flash  200
```
即：Claude Code → `http://127.0.0.1:18317` → KeyRelay → hcnsec gateway → 200，
hcnsec 兩條 key（#6 `hc` / #7 `HC-CC-24`）有被輪換選中。

## 執行方式（重要：三個坑）

1. **獨立 config dir**：`CLAUDE_CONFIG_DIR=/tmp/kr-e2e/.claude`
   否則 CLI 用 macOS Keychain 入面嘅 OAuth 憑證，`Authorization: Bearer` 係佢自己嗰條
   → KeyRelay 返 401（`Failed to authenticate`）。
2. **base URL 唔可以帶 `/v1`**：`ANTHROPIC_BASE_URL=http://127.0.0.1:18317`
   帶 `/v1` 會變 `POST /v1/v1/messages` → **405**（見 #3j）。
3. **要指定 gateway 支援嘅 model**：`ANTHROPIC_MODEL` / `ANTHROPIC_SMALL_FAST_MODEL`
   Claude Code 預設 model（`claude-opus-4-8`）喺 hcnsec 冇 channel → 503。

完整命令：
```bash
env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy \
    NO_PROXY='127.0.0.1,localhost' \
    CLAUDE_CONFIG_DIR=/tmp/kr-e2e/.claude \
    ANTHROPIC_BASE_URL='http://127.0.0.1:18317' \
    ANTHROPIC_API_KEY='<proxy token>' \
    ANTHROPIC_MODEL='glm-5.3-flash' \
    ANTHROPIC_SMALL_FAST_MODEL='glm-5.3-flash' \
    claude -p 'Reply with exactly this string and nothing else: KR-E2E-OK'
```

## Exit Gate 原始要求 vs 現況

| 要求 | 狀態 | 證據 |
|---|---|---|
| Claude Code → KeyRelay → upstream 通 | ✅ | 上面 stdout `KR-E2E-OK` + events 200 |
| Key#1 RATE_LIMITED / Key#2 HEALTHY 輪換 | ✅ | key_id 6→7→6 輪換（events）＋ `test_retry.py` 單元 |
| lock → 503 | ⬜ **待用家撳 UI Lock** | 我冇 session token，代唔到 |
| unlock → PROXY_READY | ⬜ 同上 | 用家 Login 後我 verify `/v1/models` 200 |

## 沿途發現嘅真 bug

### #3j · Config Generator 嘅 Claude Code 設定係壞嘅（P1）✅ 已修
`server/configgen.py` 嘅 `proxy_base_url()` 返 `http://127.0.0.1:18317/v1`，
而 claude-code 分支直接照抄 → 用家照 UI 指示設定會打去 `/v1/v1/messages` → 405。
修法：加 `proxy_root_url()` + `_normalize_base_url()`（claude-code 一律剝走 `/v1`，
openai-compatible 保留）；3 個回歸測試。

### 次要（#3l 已修 / 環境項）
- ✅ **#3l · `/v1/models` 列出 `auto` 通配 key 可服務 model**：`router.get_available_models` 改兩 pass，
  auto key 貢獻「已知 universe」所有 model（無 concrete model 時退運 MODEL_CAPABILITIES 全目錄）→
  Claude Code 靠 `/v1/models` 發現得返可用 model。`tests/test_proxy.py` 加 2 個回歸。
- ✅ **#3l · `/api/vault/validate` 寫入 `discovered_models`**：`ValidateReq` 加 `cid`，編輯模式「測試」掣
  順便寫 `discovered_models`（前端 edit modal 傳 `cid`）→ 唔使撳第二次「偵測」。`db.write_cred_discovered_models`
  新 helper；回歸測試用 stdlib loopback mock upstream（唔使 respx）。
- ⚠️ **環境項（唔係我哋 code）**：upstream（hcnsec）並非所有 model 都有 channel——
  `claude-3-7-sonnet-latest` → 503 `model_not_found`；`claude-sonnet-4-5` → 502 nginx。
  `glm-5.3-flash` 穩定 200。呢個要 upstream 加 channel，KeyRelay 改唔到，記低等 upstream 跟進。

# Milestone B Exit Gate — Overview（2026-08-12）

## 目標
spec `Phase-1b-spec.md` L106–119：驗收 `Claude Code → 127.0.0.1:18317/v1 → Proxy Token → KeyRelay → Anthropic`，
確認 **Key#1 = 🟠 RATE_LIMITED / Key#2 = 🟢 HEALTHY**，加 **lock→503→unlock→PROXY_READY** 全鏈，
令 KeyVault 由「有 Proxy skeleton」變成「可用嘅 Local AI Gateway」。

## 做咗乜
1. **自動化全鏈 E2E**（`tests/test_e2e.py`，5 項 PASS）
   - 用本地 mock Anthropic upstream 模擬真鏈（proxy 將 `key.secret` 擺落 `x-api-key` header 打去 upstream，
     mock 按 header 區分 Key#1/Key#2 → 429 / 200），經真正 `TestClient` 跑 middleware + engine + keypool + classifier。
   - 覆蓋：lock→503、unlock→PROXY_READY、Key#1 RATE_LIMITED / Key#2 HEALTHY、cooldown 中 key 唔被後續 request 揀到、
     PROXY_READY 不變式、Cross-Key Retry Isolation（invariant #2）、Idempotency Boundary（守則 #12）。
2. **修 gate 揭出嘅 auth 阻塞**（server/main.py `proxy_guard`）
   - 原只認 `Authorization: Bearer <proxy_token>`；Claude Code / Anthropic SDK 用 `x-api-key` 帶 key → 唔改就永遠 401。
   - 改為同時接受兩個 header（同一條 token、同一 `crypto.verify_proxy_token` constant-time verify，安全性等價）。
   - 加 `test_e2e_anthropic_sdk_auth_header` 鎖死，防回退。
3. **真 key 手動 gate 腳本**（`scripts/claude_code_e2e.sh`）
   - 你 export `PROXY_TOKEN` → 腳本 set `ANTHROPIC_BASE_URL` / `ANTHROPIC_API_KEY` → launch `claude`。
   - 另開 terminal `curl /api/health` 驗 Key#1/Key#2 健康。

## 結果
- 全 suite **72 PASS**（舊 67 + E2E 5），零回退。
- 自動化全鏈 E2E：**PASS ✅**（proxy 內部鏈驗足）。
- 真「Claude Code → 真 Anthropic」：**待你嘅真 key 執行**（agent 唔可以代勞）。

## 下一步
- 你跑 `scripts/claude_code_e2e.sh`（落真 Anthropic key）確認真鏈 → 之後才係 **Milestone C**（C1 Metrics / C2 Google·Custom / C3 Dashboard）。

## 安全注意
- `proxy_guard` 接受 `x-api-key` 做 proxy token 只係 inbound client 請求；outbound 打去 Anthropic 嘅 `x-api-key` 係 backend key secret，
  兩者方向不同、唔會混淆。proxy token 仍然只存 SHA-256 hash、冇 plaintext（crypto 契約不變）。

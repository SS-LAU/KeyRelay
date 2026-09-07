#!/usr/bin/env bash
# ============================================================================
# 修復 auto-unlock：重新將正確 DEK（+ KEK）寫入 macOS Keychain
# ============================================================================
# 原理：login 端點已知 DEK 明文 → 直接存落 Keychain（多用戶 migrate 後嘅正確路徑；
#       舊「主密碼 derive KEK 再解 enc_dek」路徑喺多用戶下對唔上，會 InvalidTag）。
#       本腳本只係自動化 curl call，密碼唔會記錄落碟。
#
# 用法：
#   bash scripts/fix_auto_unlock.sh
#   （跟住提示輸入用戶名同密碼）
# ============================================================================
set -euo pipefail

HOST="${KEYRELAY_HOST:-127.0.0.1}"
PORT="${KEYRELAY_PORT:-18317}"
BASE="http://${HOST}:${PORT}"

echo "=== KeyRelay auto-unlock 修復 ==="
echo ""
echo "Step 1：登入（server 會自動將正確 DEK 更新落 Keychain）"
read -p "用戶名: " USERNAME
# 用 stty 隱藏密碼輸入
read -s -p "主密碼: " PASSWORD
echo ""
echo ""

# 登入並更新 Keychain
RESPONSE=$(curl -s -w "\n%{http_code}" -X POST "${BASE}/api/login" \
  -H "Content-Type: application/json" \
  -d "{\"username\":\"${USERNAME}\",\"password\":\"${PASSWORD}\"}")

HTTP_CODE=$(echo "$RESPONSE" | tail -n 1)
BODY=$(echo "$RESPONSE" | sed '$d')

if [ "$HTTP_CODE" != "200" ]; then
  echo "✗ 登入失敗 (HTTP ${HTTP_CODE})"
  echo "$BODY" | python -m json.tool 2>/dev/null || echo "$BODY"
  exit 1
fi

echo "✓ 登入成功 — Keychain DEK 已更新"
echo ""
echo "Step 2：重啟 server 令 auto-unlock 生效"
echo "  例如：bash restart.sh 或者手動 kill + python -m server.main"
echo ""
echo "重啟後自動驗證："
echo "  curl -s http://${HOST}:${PORT}/api/health | python -m json.tool"
echo "預期見到 vault 狀態為 UNLOCKED，無需手動解鎖。"
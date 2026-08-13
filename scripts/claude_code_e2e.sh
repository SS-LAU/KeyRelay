#!/usr/bin/env bash
# ============================================================================
# Milestone B Exit Gate — 真實 Claude Code E2E 手動腳本
# ----------------------------------------------------------------------------
# 自動化部分（tests/test_e2e.py）已驗證 proxy 內部全鏈：
#   lock→503→unlock→PROXY_READY、Key#1 RATE_LIMITED、Key#2 HEALTHY、
#   cross-key 隔離、idempotency boundary、x-api-key 授權。
# 呢個腳本補「真 Claude Code → 真 upstream」嘅最後一哩，需要你嘅 key。
#
# 前置：
#   1. keyrelay 已 setup（有 vault + proxy token），未 lock
#   2. vault 入面至少有一條 provider=anthropic 嘅 key（UI 或 API 加）
#   3. 攞到 proxy token（setup 回應 / /api/proxy-token/rotate）
#
# 重點：Claude Code 用 ANTHROPIC_API_KEY 做 x-api-key 帶 proxy token，
#       proxy 已接受 x-api-key（同 Bearer 等價）。
#
# 上游 provider URL（兼容 key 用家喺度一併 set，唔使手動 export）：
#   - 真 Anthropic（預設）：唔 set 就得
#   - 你個 hcnsec 兼容 gateway：
#       KEYVAULT_ANTHROPIC_URL=https://api.hcnsec.cn bash scripts/claude_code_e2e.sh
#   ⚠️ 呢個 env 必須喺 server 啟動前設好（config.py import 嗰陣讀），
#      所以本腳本會喺背景幫你起 server，確保 env 到得到。
#   ⚠️ /v1 陷阱（live 測試實證）：
#      - Anthropic 路徑 adapter path 自帶 /v1 → ANTHROPIC_URL 唔使加 /v1 → https://api.hcnsec.cn
#      - OpenAI-compatible 路徑 adapter path = /chat/completions（無 /v1）→ OPENAI_URL 要加 /v1 → https://api.hcnsec.cn/v1
#      Claude Code 用 /v1/messages（anthropic），主要 set ANTHROPIC_URL 就得。
# ============================================================================
set -euo pipefail

HOST="${KEYRELAY_HOST:-127.0.0.1}"
PORT="${KEYRELAY_PORT:-18317}"
BASE="http://${HOST}:${PORT}"

# --- 上游 provider URL 注入位（兼容 key）------------------------------------
# 預設留空 = 真 Anthropic（server 用內置 api.anthropic.com）。
# 打你個兼容 gateway，行 same command line 一併 set 就得，唔使喺自己 shell export：
#   KEYVAULT_ANTHROPIC_URL=https://api.hcnsec.cn bash scripts/claude_code_e2e.sh
KEYVAULT_ANTHROPIC_URL="${KEYVAULT_ANTHROPIC_URL:-}"
KEYVAULT_OPENAI_URL="${KEYVAULT_OPENAI_URL:-}"
# 匯出等背景 server + claude 子進程繼承
[ -n "$KEYVAULT_ANTHROPIC_URL" ] && export KEYVAULT_ANTHROPIC_URL
[ -n "$KEYVAULT_OPENAI_URL" ] && export KEYVAULT_OPENAI_URL

KEYRELAY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# --- 如果 proxy 未起，喺背景幫你起（帶 upstream env）-----------------------
probe_server() { curl -s -o /dev/null --max-time 2 "${BASE}/v1/models" 2>/dev/null; }

if ! probe_server; then
  echo "== proxy 未起，喺背景起 server（upstream env: ${KEYVAULT_ANTHROPIC_URL:-<default anthropic>}）=="
  if [ ! -f "${KEYRELAY_DIR}/server/main.py" ]; then
    echo "⚠️ 搵唔到 ${KEYRELAY_DIR}/server/main.py，請確認腳本位於 keyrelay/scripts/ 下"
    exit 3
  fi
  # 起 server（env 已 export，會繼承）
  ( cd "$KEYRELAY_DIR" && python -m server.main >/tmp/keyrelay_e2e.log 2>&1 ) &
  SERVER_PID=$!
  # 等 ready（最長 15s）
  for _ in $(seq 1 30); do
    if probe_server; then break; fi
    sleep 0.5
  done
  if ! probe_server; then
    echo "⚠️ server 起唔到，睇 log："
    echo "    tail -n 30 /tmp/keyrelay_e2e.log"
    exit 3
  fi
  echo "✅ server 已起（pid ${SERVER_PID}），log: /tmp/keyrelay_e2e.log"
else
  echo "== proxy 已經聽緊 ${BASE} =="
  if [ -n "$KEYVAULT_ANTHROPIC_URL" ]; then
    echo "⚠️ 注意：server 已經起緊，upstream env 只係 server 啟動嗰陣讀一次。"
    echo "   如果呢個 server 係你手動起、冇帶 KEYVAULT_ANTHROPIC_URL，請 kill 佢再跑本腳本。"
  fi
fi

# --- 1) 攞 proxy token（reveal-once，印一次）-------------------------------
echo "== 攞 proxy token（rotate 出一個 fresh token）=="
if [ -z "${PROXY_TOKEN:-}" ]; then
  echo "PROXY_TOKEN 未設定。請喺 UI 或者 call /api/proxy-token/rotate 攞，"
  echo "再 export PROXY_TOKEN=xxxxxxxx 後重跑本腳本，或者："
  echo "  PROXY_TOKEN=xxxx KEYVAULT_ANTHROPIC_URL=https://api.hcnsec.cn bash scripts/claude_code_e2e.sh"
  echo "（需要 session + csrf header，建議直接用 UI 嘅「客戶端設定」卡複製。）"
  exit 2
fi

# --- 2) 確認 proxy 聽緊 + PROXY_READY（用 token）---------------------------
echo "== 探測 ${BASE}/v1/models（帶 proxy token）=="
curl -s -o /dev/null -w "models HTTP %{http_code}\n" \
  -H "x-api-key: ${PROXY_TOKEN}" "${BASE}/v1/models" || {
    echo "proxy 冇反應（token 錯？）。"
    exit 3
  }

# --- 3) 起 Claude Code，指去 proxy ---------------------------------------
echo "== 起 Claude Code（指向 KeyRelay）=="
export ANTHROPIC_BASE_URL="${BASE}/v1"
export ANTHROPIC_API_KEY="${PROXY_TOKEN}"
echo "ANTHROPIC_BASE_URL=${ANTHROPIC_BASE_URL}"
echo "ANTHROPIC_API_KEY=<proxy_token 已注入>"
echo "upstream: ${KEYVAULT_ANTHROPIC_URL:-<default api.anthropic.com>}"
echo ""
echo "跟手喺 Claude Code 入便發一句嘢（例如 'hi'）。預期："
echo "  - 第 1 條 key 如果撞 429 → cooldown → 自動跳第 2 條 key"
echo "  - 成功回應"
echo ""
echo "跑完，另開 terminal 查健康："
echo "  curl -s -H 'x-api-key: \$PROXY_TOKEN' ${BASE}/api/health | python -m json.tool"
echo "預期見到 key#1 = rate_limited、key#2 = healthy（或相反，視乎邊條先撞 limit）。"

# --- 4) 直接 launch（如果 $CLAUDE 有得用）---------------------------------
if command -v claude >/dev/null 2>&1; then
  echo "== launch claude =="
  exec claude "$@"
else
  echo ""
  echo "（呢部機冇 claude CLI；上面的 env 已經 set 好，手工喺 Claude Code 跑就得。）"
fi

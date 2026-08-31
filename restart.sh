#!/bin/bash
# KeyRelay 重啟 script — kill 舊 server + 起固定 code 新 server
# 用法：./restart.sh
set -e

PORT=18317
echo "🔍 搵 port $PORT 嘅舊 process..."
PIDS=$(lsof -ti:$PORT 2>/dev/null || true)
if [ -n "$PIDS" ]; then
  echo "   kill: $PIDS"
  kill $PIDS 2>/dev/null || true
  sleep 2
else
  echo "   冇舊 process"
fi

echo "🚀 起 server (port $PORT)..."
cd "$(dirname "$0")"

# 揀依賴齊全嘅 python：項目 .venv 優先，其次 managed venv
# （直接用裸 uvicorn 會因 PATH 唔同搵唔到，故此用絕對路徑）
# 只 check uvicorn 唔夠 —— 缺 argon2/cryptography 會喺 import 期先死，故此一次過驗全套
PY=""
for cand in "$(pwd)/.venv/bin/python3" /Users/sum/.workbuddy/binaries/python/envs/default/bin/python3; do
  if [ -x "$cand" ] && "$cand" -c "import uvicorn,fastapi,argon2,cryptography,httpx,pydantic" >/dev/null 2>&1; then
    PY="$cand"; break
  fi
done
if [ -z "$PY" ]; then
  echo "❌ 搵唔到依賴齊全嘅 python（試過 .venv 同 managed venv）"
  echo "   需要：uvicorn fastapi argon2-cffi cryptography httpx pydantic"
  exit 1
fi
echo "   python: $PY"

# nohup：閂 terminal 都唔會死
nohup "$PY" -m uvicorn server.main:app --host 127.0.0.1 --port $PORT > /tmp/keyrelay-server.log 2>&1 &
sleep 3

echo "✅ 驗證："
curl --noproxy '*' -s -o /dev/null -w "   /api/status: %{http_code}\n" http://127.0.0.1:$PORT/api/status
curl --noproxy '*' -s -o /dev/null -w "   /api/health (same-origin): %{http_code}  ← 應 401 唔係 403\n" http://127.0.0.1:$PORT/api/health
echo "🌐 Browser: http://127.0.0.1:$PORT"

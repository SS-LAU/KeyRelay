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
uvicorn server.main:app --host 127.0.0.1 --port $PORT &
sleep 3

echo "✅ 驗證："
curl --noproxy '*' -s -o /dev/null -w "   /api/status: %{http_code}\n" http://127.0.0.1:$PORT/api/status
curl --noproxy '*' -s -o /dev/null -w "   /api/health (same-origin): %{http_code}  ← 應 401 唔係 403\n" http://127.0.0.1:$PORT/api/health
echo "🌐 Browser: http://127.0.0.1:$PORT"

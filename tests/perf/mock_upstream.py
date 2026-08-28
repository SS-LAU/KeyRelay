"""Mock upstream — 模擬一個健康 openai-compatible endpoint。
用途：唔使 KeyRelay vault / 真 NVIDIA key，就能跑 k6 SLA 腳本，驗證
      k6 腳本本身 + SLA threshold 啱唔啱（p95<500 / 錯誤率<1% / fail-fast）。

跑：
    cd /Users/sum/Projects/KeyRelay/tests/perf
    . ../../.venv/bin/activate
    python -m uvicorn mock_upstream:app --port 18888 --log-level warning

然後（另一 shell）：
    KEYRELAY_BASE_URL=http://127.0.0.1:18888 KEYRELAY_MODEL=gpt-4o \
    k6 run tests/perf/chat_completions.js

注意：呢個只驗證「測試腳本 + SLA 門禁」層，唔係測真·KeyRelay proxy。
真·live 測試要 vault 開鎖（admin 密碼 或 recovery_key）+ key model 轉 minimax-m3。
"""
import asyncio
import random

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "gpt-4o", "object": "model", "owned_by": "mock"}]}


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    # 模擬 20-120ms upstream 延遲（健康 upstream 合理範圍，SLA p95<500 應過）
    await asyncio.sleep(random.uniform(0.02, 0.12))
    return JSONResponse(
        {
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "model": body.get("model", "gpt-4o"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "pong"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )

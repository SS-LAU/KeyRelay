"""KeyRelay Proxy 路由 — /v1/*。認證與狀態檢查由 main.py 嘅 proxy_guard middleware 做。"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import db
from . import engine, provider as P
from . import router as _router

router = APIRouter()


def _err(e: Exception, status: int):
    return JSONResponse(status_code=status, content={"error": str(e)})


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON", 400)
    if body.get("stream"):
        return StreamingResponse(
            _stream("openai", body, getattr(request.state, "agent_id", None)),
            media_type="text/event-stream",
        )
    try:
        return await engine.handle("openai", body, agent_id=getattr(request.state, "agent_id", None))
    except engine.ProxyError as e:
        return _err(e.detail, e.status)


@router.post("/v1/messages")
async def messages(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON", 400)
    if body.get("stream"):
        return StreamingResponse(
            _stream("anthropic", body, getattr(request.state, "agent_id", None)),
            media_type="text/event-stream",
        )
    try:
        return await engine.handle("anthropic", body, agent_id=getattr(request.state, "agent_id", None))
    except engine.ProxyError as e:
        return _err(e.detail, e.status)


@router.get("/v1/models")
async def models():
    # Phase 2A: 動態聚合所有 healthy key 的 model（via Router）
    rtr = _router.get_router()
    if rtr is not None:
        data = rtr.get_available_models()
        return {"object": "list", "data": data}

    # fallback: legacy static mapping
    rows = db.list_provider_models()
    data = []
    seen = set()
    for r in rows:
        models = r["models"] or P.ADAPTERS.get(r["provider"], P.OpenAIAdapter()).default_models()
        for m in models:
            if m in seen:
                continue
            seen.add(m)
            data.append({
                "id": m,
                "object": "model",
                "provider": r["provider"],
                "owned_by": "keyvault",
            })
    return {"object": "list", "data": data}


async def _stream(provider: str, body: dict, agent_id=None):
    try:
        async for chunk in engine.handle_stream(provider, body, agent_id=agent_id):
            yield chunk
    except engine.ProxyError as e:
        yield f"event: error\ndata: {e.status} {e.detail}\n\n".encode("utf-8")

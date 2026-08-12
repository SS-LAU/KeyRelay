"""KeyRelay 鑰驛 — FastAPI 服務。只聽 127.0.0.1；無遙測、無第三方外網呼叫。

安全防護（對應 PRD §4）：
  - Origin 嚴檢：所有 /api 必須嚟自 http://127.0.0.1:PORT，防 DNS rebinding / 跨站盲寫
  - session token（body 派發，唔落 cookie）+ CSRF token（body 派發，後續經 header 帶）
  - 閒置自鎖：session 15 分鐘過期
"""
import time
import secrets
from typing import Optional

from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import config, db
from .proxy import engine, routes
from . import crypto
from . import configgen

db.init_db()

# 若已 setup 但未生成過 proxy token，補生成（plaintext 唔顯示，用家要 Rotate 先攞到）
if db.is_setup() and db.get_proxy_token_hash() is None:
    _, h = crypto.gen_proxy_token()
    db.set_proxy_token_hash(h)

app = FastAPI(title="KeyRelay 鑰驛")

app.include_router(routes.router)

# session_token -> {expiry, dek, csrf}
SESSIONS = {}


# ---------------- Proxy 防護（/v1/*）：loopback → auth(401) → state(503) → route ----------------
@app.middleware("http")
async def proxy_guard(request: Request, call_next):
    if not request.url.path.startswith("/v1"):
        return await call_next(request)
    # (1) loopback：只接受本機 peer（TCP peer 或 request hostname；伺服器綁 127.0.0.1 已限制遠端連唔到）
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1", "::ffff:127.0.0.1") and request.url.hostname not in ("127.0.0.1", "localhost"):
        return JSONResponse(status_code=403, content={"error": "proxy 只接受 loopback"})
    # (2) auth：錯/缺 token → 401（必先於 503，避免洩漏 LOCK 狀態）
    auth = request.headers.get("authorization", "")
    token = auth[len("Bearer "):] if auth.lower().startswith("bearer ") else ""
    if not token or not engine.verify_proxy_token(token):
        return JSONResponse(status_code=401, content={"error": "invalid or missing proxy token"})
    # (3) vault state：valid token + LOCKED → 503
    if not engine.proxy_ready():
        return JSONResponse(status_code=503, content={"error": "vault locked or proxy not ready"})
    return await call_next(request)



# ---------------- 防護 ----------------
@app.middleware("http")
async def origin_guard(request: Request, call_next):
    if request.url.path.startswith("/api"):
        origin = request.headers.get("origin")
        if origin != config.EXPECTED_ORIGIN:
            return JSONResponse(status_code=403, content={"error": "origin 唔啱（懷疑 DNS rebinding / 跨站）"})
    return await call_next(request)


def _auth(request: Request) -> bytes:
    token = request.headers.get("X-Session-Token")
    csrf = request.headers.get("X-CSRF-Token")
    if not token or token not in SESSIONS:
        raise HTTPException(status_code=401, detail="未解鎖或 session 過期")
    s = SESSIONS[token]
    if time.time() > s["expiry"]:
        SESSIONS.pop(token, None)
        raise HTTPException(status_code=401, detail="session 過期，請重新解鎖")
    if not csrf or csrf != s["csrf"]:
        raise HTTPException(status_code=403, detail="CSRF token 唔啱")
    # 活動中刷新 idle 計時（F11/F27：舊版 expiry 喺 unlock 時定死、唔會因活動延長 →
    # 活躍用家 15 分鐘硬被鎖；server 係 idle authority，前端 mousemove 重置 timer 無效）。
    s["expiry"] = time.time() + config.IDLE_TIMEOUT
    return s["dek"]


# ---------------- 請求體 ----------------
class SetupReq(BaseModel):
    password: str
    confirm: str


class UnlockReq(BaseModel):
    password: str


class CredReq(BaseModel):
    name: str
    category: str = "未分類"
    tags: list = []
    secret: Optional[str] = ""   # 編輯時留空 = 保留原有 secret
    expiry: str = ""
    provider: str = "openai"
    models: list = []


class ResetReq(BaseModel):
    recovery_key: str
    new_password: str


# ---------------- 路由 ----------------
@app.get("/api/status")
def api_status():
    return {"setup_done": db.is_setup()}


@app.post("/api/setup")
def api_setup(req: SetupReq):
    if db.is_setup():
        raise HTTPException(status_code=400, detail="vault 已經建立過")
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="主密碼至少 8 個字元")
    if req.password != req.confirm:
        raise HTTPException(status_code=400, detail="兩次密碼唔夾")
    recovery_key = db.create_vault(req.password)
    token = secrets.token_hex(32)
    csrf = secrets.token_hex(32)
    # DEK 唔留碟，只擺記憶體 session
    dek = db.unlock(req.password)
    SESSIONS[token] = {"expiry": time.time() + config.IDLE_TIMEOUT, "dek": dek, "csrf": csrf}
    # 生成 proxy token（只顯一次）：plaintext 回應、hash 落碟、唔存 plaintext
    proxy_plain, proxy_hash = crypto.gen_proxy_token()
    db.set_proxy_token_hash(proxy_hash)
    engine.set_unlocked()
    engine.refresh_pool(dek)
    return {"session": token, "csrf": csrf, "recovery_key": recovery_key,
            "proxy_token": proxy_plain}


@app.post("/api/unlock")
def api_unlock(req: UnlockReq):
    if not db.is_setup():
        raise HTTPException(status_code=400, detail="vault 未建立，請先 setup")
    dek = db.unlock(req.password)
    if not dek:
        raise HTTPException(status_code=401, detail="主密碼唔啱")
    token = secrets.token_hex(32)
    csrf = secrets.token_hex(32)
    SESSIONS[token] = {"expiry": time.time() + config.IDLE_TIMEOUT, "dek": dek, "csrf": csrf}
    engine.set_unlocked()
    engine.refresh_pool(dek)
    return {"session": token, "csrf": csrf}


@app.post("/api/lock")
def api_lock(request: Request, dek: bytes = Depends(_auth)):
    token = request.headers.get("X-Session-Token")
    SESSIONS.pop(token, None)
    engine.lock()  # 清 KeyPool 明文、vault → LOCKED（valid token + locked → 503 仍然成立）
    return {"ok": True}


# ---------------- Proxy Token 管理（credential，micro-contract #1）----------------
@app.get("/api/proxy-token/status")
def api_proxy_token_status(dek: bytes = Depends(_auth)):
    h = db.get_proxy_token_hash()
    return {"exists": h is not None, "masked": (h[:8] + "…") if h else None}


@app.get("/api/proxy-config")
def api_proxy_config(provider: str = "openai-compatible", dek: bytes = Depends(_auth)):
    # B6 Config Generator（後端層）：永遠返 **masked** config；
    # plaintext token 只可以喺 reveal-once 路徑（setup / rotate 回應）出現，唔入呢個 endpoint。
    # 前端「複製設定」掣會 call /api/proxy-token/rotate 攞 fresh token → 喺記憶體組裝 → copy → 清 DOM。
    try:
        cfg = configgen.build_client_config(configgen.proxy_base_url(config.HOST, config.PORT), provider)
    except ValueError:
        raise HTTPException(status_code=400, detail="唔支援嘅 provider")
    return {"config": cfg, "revealed": False}


@app.post("/api/proxy-token/rotate")
def api_proxy_token_rotate(dek: bytes = Depends(_auth)):
    # 生成新 token → 存新 hash → 舊 hash 失效；舊 config 即停（plaintext 只回應一次）
    plaintext, new_hash = crypto.gen_proxy_token()
    db.set_proxy_token_hash(new_hash)
    return {"proxy_token": plaintext}


@app.get("/api/dashboard")
def api_dashboard(dek: bytes = Depends(_auth)):
    return {"total": db.stats_total(), "expiring": db.stats_expiring(30)}


@app.get("/api/health")
def api_health(dek: bytes = Depends(_auth)):
    # B3 Health snapshot（observability / E2E 觀察）。內部態用 HealthState enum，唔用 emoji。
    return {
        "proxy_ready": engine.proxy_ready(),
        "count": len(engine.POOL.health_summary()),
        "keys": engine.POOL.health_summary(),
    }


@app.get("/api/vault")
def api_vault_list(q: str = "", dek: bytes = Depends(_auth)):
    return {"items": db.list_creds(dek, q)}


@app.post("/api/vault")
def api_vault_add(req: CredReq, dek: bytes = Depends(_auth)):
    cid = db.add_cred(dek, req.name, req.category, req.tags, req.secret, req.expiry,
                     req.provider, req.models)
    engine.refresh_pool(dek)
    return {"id": cid}


@app.get("/api/vault/{cid}/secret")
def api_vault_secret(cid: int, dek: bytes = Depends(_auth)):
    try:
        return {"secret": db.get_secret(dek, cid)}
    except LookupError:
        raise HTTPException(status_code=404, detail="搵唔到")


@app.put("/api/vault/{cid}")
def api_vault_update(cid: int, req: CredReq, dek: bytes = Depends(_auth)):
    secret = req.secret
    if not secret:
        # 編輯時留空 secret = 保留原有
        try:
            secret = db.get_secret(dek, cid)
        except LookupError:
            raise HTTPException(status_code=404, detail="搵唔到")
    db.update_cred(dek, cid, req.name, req.category, req.tags, secret, req.expiry,
                   req.provider, req.models)
    engine.refresh_pool(dek)
    return {"ok": True}


@app.delete("/api/vault/{cid}")
def api_vault_delete(cid: int, dek: bytes = Depends(_auth)):
    db.delete_cred(cid)
    engine.refresh_pool(dek)
    return {"ok": True}


@app.get("/api/recovery/status")
def api_recovery_status(dek: bytes = Depends(_auth)):
    return {"has_recovery": db.meta_get("recovery_hash") is not None}


@app.post("/api/recovery/reset")
def api_recovery_reset(req: ResetReq):
    try:
        new_rk = db.reset_with_recovery(req.recovery_key, req.new_password)
    except PermissionError:
        raise HTTPException(status_code=403, detail="recovery key 唔啱")
    return {"recovery_key": new_rk}


@app.get("/api/backup")
def api_backup(dek: bytes = Depends(_auth)):
    return db.export_backup()


@app.post("/api/backup")
def api_backup_import(payload: dict, dek: bytes = Depends(_auth)):
    db.import_backup(payload)
    return {"ok": True}


# ---------------- 靜態前端 ----------------
app.mount("/", StaticFiles(directory=config.STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning")

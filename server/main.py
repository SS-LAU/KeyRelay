"""KeyRelay 鑰驛 — FastAPI 服務。只聽 127.0.0.1；無遙測、無第三方外網呼叫。

安全防護（對應 PRD §4）：
  - Origin 嚴檢：所有 /api 必須嚟自 http://127.0.0.1:PORT，防 DNS rebinding / 跨站盲寫
  - session token（body 派發，唔落 cookie）+ CSRF token（body 派發，後續經 header 帶）
  - 閒置自鎖：session 15 分鐘過期
"""
import time
import asyncio
import secrets
import json
import hmac
import hashlib
import threading
import httpx
import datetime as dt
from typing import Optional

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, Depends, Query, BackgroundTasks
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import config, db
from .proxy import engine, routes
from .proxy.keypool import SelectionPolicy
from .proxy import budget as _budget
from . import crypto
from . import configgen
from . import backup as _backup
from . import jwt as _jwt

db.init_db()
_jwt.load_revoked()  # Phase 2D-2：開機載入 revoked jti 黑名單入記憶體
db.reload_agent_tokens()  # Phase 2 後段：開機載入 per-agent token map 入記憶體
db.reload_service_tokens()  # Phase 2E：開機載入 service token map 入記憶體（M2M 長期憑證）

# 若已 setup 但未生成過 proxy token，補生成（plaintext 唔顯示，用家要 Rotate 先攞到）
if db.is_setup() and db.get_proxy_token_hash() is None:
    _, h = crypto.gen_proxy_token()
    db.set_proxy_token_hash(h)

# Phase 2：background loops（健康檢查 + agent 自動掃描 + check-in + notify）
_health_task = None
_last_scheduled_check = 0.0
_agent_scan_task = None
_last_agent_scan = 0.0
_checkin_task = None
_notify_task = None
_webdav_backup_task = None    # B4 WebDAV 加密備份（要 WEBDAV_BACKUP_SCHEDULED=1 先開）


@asynccontextmanager
async def lifespan(app: "FastAPI"):
    global _health_task, _agent_scan_task, _metric_snapshot_task, _webdav_backup_task
    # Auto-unseal：嘗試從 macOS Keychain 讀取 DEK 自動解鎖（重啟免密碼）
    if db.is_setup():
        _auto_dek = db.auto_unlock()
        if _auto_dek:
            # 驗貨：Keychain 入面嘅 DEK 可能係**過期／錯嘅**（例如跑測試時寫入嘅測試 DEK、
            # 或換過 DB 但 Keychain 未更新）。唔驗就會「vault 顯示 UNLOCKED 但 pool 載唔到」
            # → /v1/* 全部 503，病徵極難對。解唔開即當冇 DEK，並清走垃圾條目。
            # 注意：唔可以用 db.list_creds 驗 —— 佢根本唔解密（食唔到 dek 參數）。
            try:
                db.verify_dek(_auto_dek)
            except Exception as e:
                print(f"[keyrelay] auto-unseal 失敗：Keychain DEK 解唔開憑證"
                      f"（{type(e).__name__}）→ 當 locked 處理並清除殘留條目")
                _auto_dek = None
                db.remove_dek_from_keychain()
                db.remove_kek_from_keychain()
            if _auto_dek:
                UNLOCKED["dek"] = _auto_dek
                engine.set_unlocked()
                engine.refresh_pool(_auto_dek)
    if config.HEALTH_CHECK_ENABLED:
        _health_task = asyncio.create_task(_health_check_loop())
    if config.AGENT_SCAN_ENABLED:
        _agent_scan_task = asyncio.create_task(_agent_scan_loop())
    if config.METRIC_SNAPSHOT_ENABLED:
        _metric_snapshot_task = asyncio.create_task(_metric_snapshot_loop())
    # B4：定時 WebDAV 加密備份（默認關；要 ENABLED=1 + SCHEDULED=1）
    if config.WEBDAV_BACKUP_SCHEDULED:
        _webdav_backup_task = asyncio.create_task(_backup.backup_loop())
    try:
        yield
    finally:
        for t in (_health_task, _agent_scan_task, _metric_snapshot_task, _webdav_backup_task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        _health_task = None
        _agent_scan_task = None
        _webdav_backup_task = None


async def _health_check_loop() -> None:
    """每 HEALTH_CHECK_INTERVAL 秒主動探活全部 key，早期發現 dead key。"""
    import server.proxy.engine as _engine
    while True:
        try:
            await _engine.POOL.probe_all()
        except Exception:
            pass
        global _last_scheduled_check
        _last_scheduled_check = time.time()
        await asyncio.sleep(config.HEALTH_CHECK_INTERVAL)


async def _checkin_loop() -> None:
    """Phase 5：每 CHECKIN_INTERVAL 秒對所有 key 進行 check-in。

    設計邊界：
    - 重用現有 probe_all 邏輯（透過健康檢查結果推導 check-in 狀態）
    - 健康檢查通過 → last_checkin_at 更新為現在，miss 歸零
    - 探活失敗 → checkin_miss_count +1；達到 KEY_CHECKIN_THRESHOLD 觸發標記離線
    - 週期： CHECKIN_INTERVAL（預設 300s），較健康檢查（30s）寬鬆，減少網絡抖動誤判
    """
    import server.proxy.engine as _engine
    import asyncio
    while True:
        try:
            await _engine.POOL.probe_all()
        except Exception:
            pass
        await asyncio.sleep(config.CHECKIN_INTERVAL)

async def _notify_loop() -> None:
    """Phase 6：輪詢檢查所有 key 的 notify 狀態（備用機制）。

    設計邊界：
    - 每 HEALTH_CHECK_INTERVAL 檢查一次 key 是否已觸發警報閾值
    - 透過靜態方法讀取 engine.POOL._keys 獲取當前 key 列表
    - 避免與 probe_all 重疊：僅在 checkin_miss_count 達標但尚未發送過時觸發
    """
    import server.proxy.engine as _engine
    import asyncio
    while True:
        try:
            async for k in _engine.POOL._akeys():
                if k.checkin_miss_count >= config.KEY_CHECKIN_THRESHOLD and not k.notified_threshold:
                    # 模擬 probe_all 內的邏輯觸發 Webhook
                    if config.NOTIFY_ENABLED and config.NOTIFY_WEBHOOK:
                        import asyncio
                        import httpx
                        async def _send_notify():
                            try:
                                notify_payload = {
                                    "key_id": k.id,
                                    "key_name": k.name,
                                    "provider": k.provider,
                                    "miss_count": k.checkin_miss_count,
                                    "reason": "checkin_miss_threshold",
                                    "last_checkin_at": k.last_checkin_at,
                                    "timestamp": __import__('time').time()
                                }
                                async with httpx.AsyncClient(timeout=10) as client:
                                    await client.post(config.NOTIFY_WEBHOOK, json=notify_payload)
                            except Exception:
                                pass
                        asyncio.create_task(_send_notify())
        except Exception:
            pass
        await asyncio.sleep(config.HEALTH_CHECK_INTERVAL)


async def _agent_scan_loop() -> None:
    """每 AGENT_SCAN_INTERVAL 秒掃描全部 agent；連續失敗會指數退避（B6 成熟度）。

    `_last_agent_scan` **淨記成功時間**——舊碼失敗（except: pass）之後照 update，
    令 `/api/health` 嘅 `last_agent_scan` 同 scan-status 嘅 `last_scanned_at` 呃人
    （掃描失敗當成功）。
    """
    global _last_agent_scan
    while True:
        try:
            run_agent_scan_guarded("scheduler")
        except Exception:
            pass          # 排程唔好因為一次失敗就死；錯誤已記喺 _agent_scan_state
        _last_agent_scan = _agent_scan_state["last_success_at"]
        await asyncio.sleep(_next_scan_delay())


async def _metric_snapshot_loop() -> None:
    """每 METRIC_SNAPSHOT_INTERVAL 秒 persist in-memory metrics snapshot."""
    import server.proxy.engine as _engine
    while True:
        try:
            _engine.take_snapshot()
        except Exception:
            pass
        await asyncio.sleep(config.METRIC_SNAPSHOT_INTERVAL)


app = FastAPI(title="KeyRelay 鑰驛", lifespan=lifespan)

app.include_router(routes.router)

# Phase 2D-1：vault 解鎖後嘅 DEK（記憶體；lock 清走）。JWT 只認身份，DEK 留 server。
UNLOCKED = {"dek": None}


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
    # proxy token 接受兩個 header：
    #   Authorization: Bearer <token>   （OpenAI-compatible client / curl）
    #   x-api-key: <token>             （Anthropic SDK / Claude Code 用呢個 header 帶 key）
    # 兩者都係同一條 proxy token、同一個 constant-time verify，安全性等價。
    auth = request.headers.get("authorization", "")
    token = auth[len("Bearer "):] if auth.lower().startswith("bearer ") else ""
    if not token:
        token = request.headers.get("x-api-key", "")
    # agent_id 預設 None（global proxy token / legacy / admin）；per-agent token 命中則設返
    request.state.agent_id = None
    if not token:
        return JSONResponse(status_code=401, content={"error": "invalid or missing proxy token"})
    if engine.verify_proxy_token(token):
        pass  # 全局 proxy token：保持 agent_id=None
    else:
        aid = db.resolve_agent_token(token)
        if aid is None:
            return JSONResponse(status_code=401, content={"error": "invalid or missing proxy token"})
        request.state.agent_id = aid
    # (3) vault state：valid token + LOCKED → 503
    if not engine.proxy_ready():
        return JSONResponse(status_code=503, content={"error": "vault locked or proxy not ready"})
    return await call_next(request)



# ---------------- 防護 ----------------
def _bearer_token(request: Request) -> str:
    """由 Authorization: Bearer / x-api-key 抽 token（同 proxy_guard 一致，兩個 header 等價）。"""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[len("Bearer "):].strip()
    return (request.headers.get("x-api-key", "") or "").strip()


def _valid_human_jwt(token: str) -> bool:
    """只驗 JWT 簽名 + 過期 + revoke（唔查 vault 解鎖——解鎖係應用層職責）。

    用喺 origin_guard 豁免：人類 token 係 header-based（唔落 cookie），跨站攻擊者冇法
    自動附上受害者 token，所以即使瀏覽器 Origin 唔等於 EXPECTED_ORIGIN（localhost /
    preview proxy / 唔同 port）都唔使 403，避免誤殺真人匯出。

    必須有 sub + role 先知係人類 token（service token 係 opaque 字串，過 verify 會 raise，
    返 False，唔會被當成人類 JWT 放過）。
    """
    if not token:
        return False
    try:
        claims = _jwt.verify(token, _jwt.get_secret())
    except Exception:
        return False
    return bool(claims.get("sub")) and bool(claims.get("role"))


# 預認證 bootstrap 端點：建立 session 嘅入口，未 login 之前根本冇 JWT，
# 硬檢會令 foreign origin（preview proxy / 唔同 port）永遠冇法登入，
# 連帶 export 等真·端點都冇 token 可用。安全上無虞——login/setup/recovery
# 都要密碼 / recovery key，跨站攻擊者冇呢啲憑證，DNS rebinding 對佢哋無用；
# 真正嘅資料端點仍然要 valid JWT，防線冇拆。
_PREAUTH_PATHS = {"/api/login", "/api/setup", "/api/status", "/api/recovery/reset",
                  "/api/providers/pricing-catalog"}  # pricing-catalog 純 metadata，公開可讀


@app.middleware("http")
async def origin_guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api") and path not in _PREAUTH_PATHS:
        origin = request.headers.get("origin")
        # same-origin（冇 Origin header 或 Origin 夾）一律放過——DNS rebinding 攻擊嚟自
        # *第唔同* origin（攻擊者 domain），自己人（dashboard same-origin）唔使查 token。
        # 真正嘅登入檢查留畀 endpoint 嘅 _auth（冇 JWT → 401）。
        if origin is not None and origin != config.EXPECTED_ORIGIN:
            # cross-origin 先嚴檢：兩類客戶端豁免
            #  1) Phase 2E M2M service token（ToolJet / WorkBuddy / curl）：唔經瀏覽器，
            #     根本冇 Origin header，硬檢會一律 403。只放行「hash 對得上嘅有效 service token」，
            #     唔可以純因為「有 Authorization header」就放行（否則等同拆咗 DNS rebinding 防線）。
            #  2) Phase 2D 人類 JWT：auth 係 header-based（唔落 cookie），跨站攻擊者冇法自動附上
            #     受害者 token，所以即使瀏覽器 Origin 唔等於 EXPECTED_ORIGIN（localhost / preview
            #     proxy / 唔同 port）都唔使 403，避免誤殺真人匯出（例如 metrics CSV 匯出）。
            #     只驗簽名+過期+revoke，唔查 vault 解鎖（解鎖由下游 _auth 把關）。
            token = _bearer_token(request)
            if db.resolve_service_token(token) is not None:
                pass  # M2M 豁免
            elif _valid_human_jwt(token):
                pass  # 人類 JWT 豁免
            else:
                return JSONResponse(status_code=403, content={"error": "origin 唔啱（懷疑 DNS rebinding / 跨站）"})
    return await call_next(request)


@app.middleware("http")
async def csp_header_middleware(request: Request, call_next):
    """Content-Security-Policy：所有 /api/* 回應統一加 CSP header，降低 dashboard XSS 風險。"""
    response = await call_next(request)
    if request.url.path.startswith("/api"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self';"
            " script-src 'self' 'unsafe-inline';"
            " style-src 'self' 'unsafe-inline';"
            " img-src 'self' data:; "
            " connect-src 'self' https://127.0.0.1:18317; "
            " frame-ancestors 'none';"
        )
    return response


def _auth(request: Request) -> bytes:
    """驗證人類 JWT（Phase 2D-1），返 DEK（bytes）。身份放 request.state.uid / request.state.role。

    **人類專用**：service token 唔會經呢度，所以所有仍然用 Depends(_auth) 嘅寫入 / 解密端點
    天然只准人類（有 15 分鐘閒置自鎖保護）。M2M 只可以行 _require_scope 授權嘅端點。
    """
    auth = request.headers.get("authorization", "")
    token = auth[len("Bearer "):] if auth.lower().startswith("bearer ") else ""
    if not token:
        token = request.headers.get("X-Session-Token", "")
    if not token:
        raise HTTPException(status_code=401, detail="未登入或 token 缺")
    try:
        claims = _jwt.verify(token, _jwt.get_secret())
    except Exception:
        raise HTTPException(status_code=401, detail="JWT 無效或過期")
    if UNLOCKED["dek"] is None:
        raise HTTPException(status_code=401, detail="vault 未解鎖")
    request.state.uid = claims["sub"]
    request.state.role = claims.get("role", "viewer")
    request.state.jti = claims.get("jti")
    # 人類角色 → scope 映射（admin 全開、viewer 只讀），令 _require_scope 對人類同機器一致
    request.state.scopes = set(db.ADMIN_SCOPES) if request.state.role == "admin" else set(db.READONLY_SCOPES)
    return UNLOCKED["dek"]


def _require_admin(request: Request) -> bytes:
    dek = _auth(request)
    if request.state.role != "admin":
        raise HTTPException(status_code=403, detail="需要 admin 權限")
    return dek


def _require_scope(*required: str, human_admin: bool = False):
    """Dependency factory：人類 JWT 或 service token 皆可，但必須齊 required scope。

    service token 分支**唔會**因為 vault 上鎖而 401（回傳 dek 可以係 None），
    所以掛咗 _require_scope 嘅端點必須自己唔用 dek（純讀 metadata / 統計）。
    human_admin=True 時，人類分支仍然要 admin（保持原有 _require_admin 行為唔放鬆）。
    """
    need = set(required)

    def dep(request: Request):
        token = _bearer_token(request) or (request.headers.get("X-Session-Token", "") or "").strip()
        info = db.resolve_service_token(token) if token else None
        if info is not None:
            request.state.uid = None
            request.state.role = "service"
            request.state.service_token_id = info["id"]
            request.state.integration = info["integration"]
            request.state.scopes = set(info["scopes"])
            missing = need - request.state.scopes
            if missing:
                raise HTTPException(status_code=403, detail=f"service token 缺 scope：{sorted(missing)}")
            db.touch_service_token(info["id"])
            return UNLOCKED["dek"]  # 可能係 None（閒置自鎖中）——讀取端點唔用 dek，所以照行
        dek = _auth(request)
        if human_admin and request.state.role != "admin":
            raise HTTPException(status_code=403, detail="需要 admin 權限")
        missing = need - set(getattr(request.state, "scopes", set()))
        if missing:
            raise HTTPException(status_code=403, detail=f"權限不足，缺 scope：{sorted(missing)}")
        return dek

    return dep


# ---------------- 請求體 ----------------
class SetupReq(BaseModel):
    password: str
    confirm: str
    username: str = "admin"


class LoginReq(BaseModel):
    username: str
    password: str


class RevokeReq(BaseModel):
    jti: Optional[str] = None      # admin 廢特定 token
    user_id: Optional[int] = None  # admin 廢某 user 全部 token（epoch）


class CreateUserReq(BaseModel):
    username: str
    password: str
    role: str = "viewer"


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
    owner_id: Optional[int] = None  # 管理員指定 owner；一般 user 唔填（用自己）
    priority: int = 0             # failover rank（細 = 首選）
    weight: int = 1              # weighted WRR（smooth weighted round robin）
    endpoint_base_url: str = ""   # 上游 URL override（custom 必填；其他可空 → 用 config 預設）
    pricing_json: Optional[dict] = None  # per-cred pricing override


class AgentReq(BaseModel):
    name: str
    type: str = "custom"            # codex | claude_code | opencode | custom
    api_base_url: str = ""
    config_path: str = ""
    credential_id: Optional[int] = None


class ResetReq(BaseModel):
    recovery_key: str
    new_password: str


# ---------------- 路由 ----------------
@app.get("/api/status")
def api_status():
    return {"setup_done": db.is_setup()}


@app.post("/api/setup")
def api_setup(req: SetupReq):
    if db.is_setup() and db.count_users() > 0:
        raise HTTPException(status_code=400, detail="vault 已經建立過")
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="主密碼至少 8 個字元")
    if req.password != req.confirm:
        raise HTTPException(status_code=400, detail="兩次密碼唔夾")
    if db.is_setup():
        # 舊單密碼 vault → 2D migrate：用舊主密碼解鎖 DEK，建 admin user
        try:
            admin_id = db.migrate_legacy_vault(req.password, req.username)
        except PermissionError:
            raise HTTPException(status_code=401, detail="舊主密碼唔啱")
        dek = db.user_dek(req.username, req.password)
        recovery_key = None
    else:
        recovery_key, _jsecret = db.bootstrap_vault(req.username, req.password, role="admin")
        admin_id = db.get_user_by_username(req.username)["id"]
        dek = db.user_dek(req.username, req.password)
    # proxy token（只顯一次）：plaintext 回應、hash 落碟
    proxy_plain, proxy_hash = crypto.gen_proxy_token()
    db.set_proxy_token_hash(proxy_hash)
    UNLOCKED["dek"] = dek
    engine.set_unlocked()
    engine.refresh_pool(dek)
    # Auto-unseal：將 vault-level KEK 存入 macOS Keychain（重啟後免密碼）
    db.save_kek_to_keychain(db.crypto.derive_kek(req.password.encode("utf-8"), db.crypto._unb64(db.meta_get("salt"))))
    # Auto-unseal（多用戶 migrate 後嘅正確路徑）：已知 DEK 明文 → 直存 Keychain
    db.save_dek_to_keychain(dek)
    db.seal_canary(dek)  # #3h：開機時用嚟驗 Keychain DEK 係咪屬於呢個 vault
    token = _jwt.create({"sub": admin_id, "role": "admin"}, _jwt.get_secret())
    # 全新 bootstrap 分支 recovery_key 有值；migrate 分支已 explicit 設 None（舊 vault 無 recovery key）
    return {"session": token, "csrf": token, "recovery_key": recovery_key,
            "proxy_token": proxy_plain, "role": "admin"}


@app.post("/api/login")
def api_login(req: LoginReq):
    if not db.is_setup():
        raise HTTPException(status_code=400, detail="vault 未建立，請先 setup")
    dek = db.user_dek(req.username, req.password)
    if not dek:
        raise HTTPException(status_code=401, detail="用戶名或密碼唔啱")
    u = db.get_user_by_username(req.username)
    UNLOCKED["dek"] = dek
    engine.set_unlocked()
    engine.refresh_pool(dek)
    # Auto-unseal：將 vault-level KEK 存入 macOS Keychain
    db.save_kek_to_keychain(db.crypto.derive_kek(req.password.encode("utf-8"), db.crypto._unb64(db.meta_get("salt"))))
    # Auto-unseal（多用戶 migrate 後嘅正確路徑）：已知 DEK 明文 → 直存 Keychain
    db.save_dek_to_keychain(dek)
    db.seal_canary(dek)  # #3h：開機時用嚟驗 Keychain DEK 係咪屬於呢個 vault
    token = _jwt.create({"sub": u["id"], "role": u["role"]}, _jwt.get_secret())
    return {"session": token, "csrf": token, "role": u["role"]}


@app.post("/api/lock")
def api_lock(dek: bytes = Depends(_auth)):
    UNLOCKED["dek"] = None
    engine.lock()  # 清 KeyPool 明文、vault → LOCKED
    db.remove_kek_from_keychain()  # 清 Keychain KEK（強制下次手動解鎖）
    db.remove_dek_from_keychain()  # 清 Keychain DEK（強制下次手動解鎖）
    return {"ok": True}


@app.get("/api/me")
def api_me(request: Request, dek: bytes = Depends(_auth)):
    return {"uid": request.state.uid, "role": request.state.role}


# ---------- 設定（Phase 3：後端讀 vault_meta / PATCH 寫回）----------
class SettingUpdateReq(BaseModel):
    idle_timeout_minutes: Optional[int] = None
    selection_policy: Optional[str] = None


@app.get("/api/settings")
def api_settings_get(dek: bytes = Depends(_auth)):
    raw = db.meta_get("idle_timeout_minutes")
    pol = db.meta_get("selection_policy")
    return {
        "idle_timeout_minutes": int(raw) if raw else 15,
        "selection_policy": SelectionPolicy.from_str(pol).value,
    }


@app.patch("/api/settings")
def api_settings_update(req: SettingUpdateReq, _admin=Depends(_require_admin)):
    if req.idle_timeout_minutes is not None:
        v = int(req.idle_timeout_minutes)
        if not (5 <= v <= 60):
            raise HTTPException(status_code=400, detail="idle_timeout_minutes 必須係 5-60")
        db.meta_set("idle_timeout_minutes", str(v))
    if req.selection_policy is not None:
        try:
            SelectionPolicy(req.selection_policy)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="selection_policy 必須係 " + " / ".join(SelectionPolicy.all_values()),
            )
        db.meta_set("selection_policy", req.selection_policy)
        engine.set_selection_policy(req.selection_policy)
    idle = db.meta_get("idle_timeout_minutes")
    pol = db.meta_get("selection_policy")
    return {
        "idle_timeout_minutes": int(idle) if idle else 15,
        "selection_policy": SelectionPolicy.from_str(pol).value,
    }


@app.get("/api/users")
def api_users_list(_ctx=Depends(_require_scope("users:read", human_admin=True))):
    # 人類仍然要 admin（同以前一樣）；service token 要有 users:read
    return {"users": db.list_users()}


@app.post("/api/users")
def api_users_create(req: CreateUserReq, _admin=Depends(_require_admin)):
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="密碼至少 8 個字元")
    if req.role not in ("admin", "viewer"):
        raise HTTPException(status_code=400, detail="role 必須係 admin 或 viewer")
    dek = UNLOCKED["dek"]
    if not dek:
        raise HTTPException(status_code=400, detail="vault 未解鎖")
    try:
        uid = db.create_user(req.username, req.password, dek, req.role)
    except RuntimeError:
        raise HTTPException(status_code=400, detail="username 已存在")
    return {"id": uid, "username": req.username, "role": req.role}


@app.delete("/api/users/{uid}")
def api_users_delete(uid: int, _admin=Depends(_require_admin)):
    if db.count_users() <= 1:
        raise HTTPException(status_code=400, detail="最後一個 user 唔可以刪")
    db.delete_user(uid)
    db.set_revoked_epoch("user", uid)  # Phase 2D-2：廢咗 user 嘅所有 token
    return {"ok": True}


# ---------------- Service Token（Phase 2E：M2M 長期憑證）----------------
# 全部管理端點都係 admin + 人類專用（_require_admin）——service token 唔可以自我發卡 / 自我升權。
class ServiceTokenReq(BaseModel):
    name: str = ""
    integration: str = "custom"      # tooljet / workbuddy / custom
    scopes: Optional[list] = None    # None → 跟 integration 預設最小權限
    expiry: str = ""                 # 空 = 永不過期；否則 YYYY-MM-DD


class ServiceTokenPatchReq(BaseModel):
    name: Optional[str] = None
    scopes: Optional[list] = None
    active: Optional[bool] = None
    expiry: Optional[str] = None


# ---------------- Webhook（Phase 2E：webhook:send / webhook:receive）----------------
class WebhookSubscriberReq(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    events: Optional[list] = None
    secret: str = ""
    active: Optional[bool] = None


class WebhookSendReq(BaseModel):
    subscriber_id: int
    event: str = "message"
    payload: Optional[dict] = None


class WebhookReceiveReq(BaseModel):
    event: str = "message"
    payload: Optional[dict] = None


@app.get("/api/service-tokens/scopes")
def api_service_token_scopes(_admin=Depends(_require_admin)):
    """可授權 scope 白名單 + 每個 integration 嘅預設最小權限（畀 UI 用）。
    必須註冊喺 /api/service-tokens/{sid} 之前，否則 'scopes' 會當 int 路徑參數 → 422。"""
    return {"scopes": sorted(db.SCOPES), "presets": db.INTEGRATION_SCOPES}


@app.post("/api/service-tokens")
def api_service_token_create(req: ServiceTokenReq, _admin=Depends(_require_admin)):
    """新增 service token。plaintext 只此一次回傳，之後只剩 sha256 hash。"""
    integration = (req.integration or "custom").strip().lower()
    if req.scopes is not None:
        bad = [s for s in req.scopes if s not in db.SCOPES]
        if bad:
            raise HTTPException(status_code=400, detail=f"unknown scope：{bad}")
    plaintext, sid = db.create_service_token(req.name, integration, req.scopes, req.expiry or "")
    row = db.get_service_token(sid)
    return {"token": plaintext, "warning": "plaintext 只顯示一次，請即刻抄走", **row}


@app.get("/api/service-tokens")
def api_service_token_list(_admin=Depends(_require_admin)):
    return {"service_tokens": db.list_service_tokens()}


@app.get("/api/service-tokens/{sid}")
def api_service_token_get(sid: int, _admin=Depends(_require_admin)):
    row = db.get_service_token(sid)
    if not row:
        raise HTTPException(status_code=404, detail="service token 唔存在")
    return row


@app.patch("/api/service-tokens/{sid}")
def api_service_token_patch(sid: int, req: ServiceTokenPatchReq, _admin=Depends(_require_admin)):
    if req.scopes is not None:
        bad = [s for s in req.scopes if s not in db.SCOPES]
        if bad:
            raise HTTPException(status_code=400, detail=f"unknown scope：{bad}")
    row = db.update_service_token(
        sid, name=req.name, scopes=req.scopes, active=req.active, expiry=req.expiry
    )
    if not row:
        raise HTTPException(status_code=404, detail="service token 唔存在")
    return row


@app.post("/api/service-tokens/{sid}/revoke")
def api_service_token_revoke(sid: int, _admin=Depends(_require_admin)):
    """軟撤銷：即時失效，保留審計紀錄（use_count / last_used）。"""
    if not db.revoke_service_token(sid):
        raise HTTPException(status_code=404, detail="service token 唔存在")
    return {"ok": True, "id": sid, "active": False}


@app.delete("/api/service-tokens/{sid}")
def api_service_token_delete(sid: int, _admin=Depends(_require_admin)):
    if not db.delete_service_token(sid):
        raise HTTPException(status_code=404, detail="service token 唔存在")
    return {"ok": True}


# ---------------- Webhook（Phase 2E）----------------
def _deliver_webhook(sub: dict, event: str, payload) -> dict:
    """向已註冊 subscriber 派送（httpx trust_env=False 避 proxy trap）。
    回傳 {ok, status, detail}。SSRF 安全：subscriber.url 建立時已驗證 http/https，
    而家 send 只去已註冊 subscriber，token 唔可以指定 arbitrary URL。
    附 HMAC-SHA256 簽章（X-KeyRelay-Signature）畀接收端驗證來源。"""
    url = sub["url"]
    body = json.dumps({"event": event, "payload": payload, "subscriber": sub["name"]}, ensure_ascii=False)
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    detail = ""
    status = None
    try:
        sig = hmac.new(sub["secret"].encode(), body.encode(), hashlib.sha256).hexdigest()
        verify_tls = getattr(config, "VERIFY_UPSTREAM_TLS", True)
        with httpx.Client(trust_env=False, timeout=5.0, follow_redirects=False,
                          verify=verify_tls) as cli:
            r = cli.post(url, content=body.encode("utf-8"),
                         headers={"Content-Type": "application/json",
                                   "X-KeyRelay-Event": event,
                                   "X-KeyRelay-Signature": "sha256=" + sig})
        status = r.status_code
        ok = 200 <= status < 300
        if not ok:
            detail = f"upstream 返 {status}"
    except httpx.HTTPError as e:
        ok = False
        detail = f"派送失敗: {type(e).__name__}"
    except Exception as e:
        ok = False
        detail = str(e)[:200]
    db.record_webhook_delivery(sub["id"], ok, status)
    db.log_webhook_event("outbound", sub["name"], event, payload,
                         "delivered" if ok else "failed", detail, ts if ok else "")
    return {"ok": ok, "status": status, "detail": detail}


@app.get("/api/webhooks")
def api_webhooks_list(_admin=Depends(_require_admin)):
    return {"webhooks": db.list_webhook_subscribers()}


@app.post("/api/webhooks")
def api_webhooks_create(req: WebhookSubscriberReq, _admin=Depends(_require_admin)):
    """註冊 webhook subscriber。secret 留空自動生成（只顯一次）。"""
    try:
        wid = db.create_webhook_subscriber(req.name, req.url, req.events, req.secret)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    row = db.get_webhook_subscriber(wid)
    return {"id": wid, "secret": row["secret"],
            "warning": "secret 只顯示一次，接收端要用佢驗證 X-KeyRelay-Signature", **row}


@app.get("/api/webhooks/{wid}")
def api_webhooks_get(wid: int, _admin=Depends(_require_admin)):
    row = db.get_webhook_subscriber(wid)
    if not row:
        raise HTTPException(status_code=404, detail="webhook subscriber 唔存在")
    return row


@app.patch("/api/webhooks/{wid}")
def api_webhooks_patch(wid: int, req: WebhookSubscriberReq, _admin=Depends(_require_admin)):
    try:
        row = db.update_webhook_subscriber(wid, name=req.name, url=req.url,
                                           events=req.events, active=req.active)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not row:
        raise HTTPException(status_code=404, detail="webhook subscriber 唔存在")
    return row


@app.delete("/api/webhooks/{wid}")
def api_webhooks_delete(wid: int, _admin=Depends(_require_admin)):
    if not db.delete_webhook_subscriber(wid):
        raise HTTPException(status_code=404, detail="webhook subscriber 唔存在")
    return {"ok": True}


@app.post("/api/webhook/send")
def api_webhook_send(req: WebhookSendReq, _ctx=Depends(_require_scope("webhook:send"))):
    """service token（workbuddy）觸發向已註冊 subscriber 派送。"""
    sub = db.get_webhook_subscriber(req.subscriber_id)
    if not sub:
        raise HTTPException(status_code=404, detail="webhook subscriber 唔存在")
    if not sub["active"]:
        raise HTTPException(status_code=400, detail="subscriber 已停用")
    result = _deliver_webhook(sub, req.event, req.payload)
    return {"subscriber_id": req.subscriber_id, **result}


@app.post("/api/webhook/receive")
def api_webhook_receive(req: WebhookReceiveReq, request: Request,
                       _ctx=Depends(_require_scope("webhook:receive"))):
    """service token（workbuddy）入站事件：記低 audit log，回 202。"""
    src = getattr(request.state, "integration", None) or "service"
    eid = db.log_webhook_event("inbound", src, req.event, req.payload, "received")
    return JSONResponse(status_code=202, content={"id": eid, "status": "received"})


# ---------------- Token revocation（Phase 2D-2）----------------
@app.post("/api/auth/revoke")
def api_revoke(req: RevokeReq, request: Request, dek: bytes = Depends(_auth)):
    """廢 token。
    - 空 body → 廢自己當前 token（logout）
    - user_id → admin 廢該 user 全部 token（epoch）
    - jti     → admin 廢指定 token（或用家廢自己嗰條）
    """
    if req.user_id is not None:
        if request.state.role != "admin":
            raise HTTPException(status_code=403, detail="需要 admin 權限")
        db.set_revoked_epoch("user", req.user_id)
        return {"ok": True, "scope": "user", "uid": req.user_id}
    if req.jti is not None:
        if request.state.role != "admin" and req.jti != request.state.jti:
            raise HTTPException(status_code=403, detail="只可以廢自己嘅 token")
        _jwt.revoke_jti(req.jti)
        return {"ok": True, "scope": "jti", "jti": req.jti}
    # 空 body：廢自己當前 token
    if request.state.jti:
        _jwt.revoke_jti(request.state.jti)
    return {"ok": True, "scope": "self"}


@app.post("/api/auth/revoke-all")
def api_revoke_all(_admin=Depends(_require_admin)):
    """admin 全員登出（所有 iat < 現在所有 token 失效）。"""
    db.set_revoked_epoch("all")
    return {"ok": True, "scope": "all"}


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
def api_dashboard(_ctx=Depends(_require_scope("dashboard:read"))):
    return {"total": db.stats_total(), "expiring": db.stats_expiring(30)}


def _gateway_state(proxy_ready: bool, hs: list) -> str:
    """B5 #2 Gateway 三態（後端做 source of truth，前端 fallback 同一套定義）。

    down        → proxy 未就緒（vault locked / pool 空 / 無 proxy token）
    degraded    → proxy 就緒但有 key 非 healthy（部分降級仍服務）
    operational → proxy 就緒且全部 key healthy
    """
    if not proxy_ready:
        return "down"
    if any(k.get("health") != "healthy" for k in hs or []):
        return "degraded"
    return "operational"


def _provider_readiness(hs: list) -> list:
    """B5 #2 per-provider readiness：每個 provider 獨立三態。

    同一套 state 定義（同 gateway）：
      down        → 冇任何 healthy key（呢個 provider 服務唔到）
      degraded    → 有 healthy 但亦有非 healthy（部分降級仍服務）
      operational → 全部 key healthy
    排序：最嚴重行先（down → degraded → operational），再按 provider 名。
    """
    acc: dict = {}
    for k in hs or []:
        p = k.get("provider") or "unknown"
        e = acc.setdefault(p, {"provider": p, "total": 0, "healthy": 0,
                               "levels": {}, "unhealthy": []})
        e["total"] += 1
        h = k.get("health") or "unknown"
        e["levels"][h] = e["levels"].get(h, 0) + 1
        if h == "healthy":
            e["healthy"] += 1
        else:
            e["unhealthy"].append(k.get("name") or k.get("key_id"))
    out = []
    for e in acc.values():
        if e["healthy"] == 0:
            e["state"] = "down"
        elif e["healthy"] < e["total"]:
            e["state"] = "degraded"
        else:
            e["state"] = "operational"
        out.append(e)
    _SEV = {"down": 0, "degraded": 1, "operational": 2}
    out.sort(key=lambda x: (_SEV[x["state"]], x["provider"]))
    return out


@app.get("/api/health")
def api_health(_ctx=Depends(_require_scope("health:read"))):
    # B3 Health snapshot（observability / E2E 觀察）。內部態用 HealthState enum，唔用 emoji。
    # Phase 5：加入 check-in 狀態
    # B5 #2：Gateway 三態 + per-provider readiness
    hs = engine.POOL.health_summary()
    result = {
        "proxy_ready": engine.proxy_ready(),
        "count": len(hs),
        "keys": hs,
        "last_scheduled_check": _last_scheduled_check,
        "scheduler_running": bool(_health_task and not _health_task.done()),
        "last_agent_scan": _last_agent_scan,
        "agent_scanner_running": bool(_agent_scan_task and not _agent_scan_task.done()),
        "gateway_state": _gateway_state(engine.proxy_ready(), hs),
        "providers": _provider_readiness(hs),
    }
    # 加入每個 key 的 check-in 統計（若 CHECKIN_ENABLED 開啟）
    if config.CHECKIN_ENABLED:
        result["checkin"] = {
            "enabled": True,
            "interval": config.CHECKIN_INTERVAL,
            "threshold": config.KEY_CHECKIN_THRESHOLD,
            "keys": [
                {
                    "key_id": k["key_id"],
                    "name": k["name"],
                    "provider": k["provider"],
                    "last_checkin_at": k.get("last_checkin_at", 0),
                    "checkin_miss_count": k.get("checkin_miss_count", 0),
                    "healthy": k.get("last_probe_ok", None),
                }
                for k in hs
            ],
        }
    return result


@app.get("/api/metrics")
def api_metrics(request: Request, _ctx=Depends(_require_scope("metrics:read"))):
    # C1 Metrics snapshot（observability / dashboard data source）
    snap = engine.proxy_metrics()
    # Phase 2C-2：附 budget 狀態
    snap["budget"] = _budget.tracker.state()
    # #3d viewer owner-scoping：只見自己 key 嘅 metrics
    if request.state.role == "viewer":
        owned = db.owned_cred_ids(request.state.uid, False)
        snap = _scope_metrics_snapshot(snap, owned)
        snap["budget"] = _scope_budget_states(snap["budget"], owned)
    return snap


@app.get("/api/budget")
def api_budget(request: Request, _ctx=Depends(_require_scope("budget:read"))):
    # 合併 key 名（POOL）畀前端顯示
    name_by_id = {k.id: k.name for k in engine.POOL.get_all_keys()}
    state = _budget.tracker.state()
    for s in state:
        s["key_name"] = name_by_id.get(s["key_id"], f"key#{s['key_id']}")
    # #3d viewer owner-scoping：只見自己 key 嘅 budget
    if request.state.role == "viewer":
        state = _scope_budget_states(state, db.owned_cred_ids(request.state.uid, False))
    return {"budgets": state}


class BudgetReq(BaseModel):
    key_id: int
    limit_usd: float


@app.post("/api/budget")
def api_budget_set(req: BudgetReq, dek: bytes = Depends(_require_admin)):
    _budget.tracker.set_budget(req.key_id, req.limit_usd)
    return {"ok": True, "key_id": req.key_id, "limit_usd": req.limit_usd}


# ---------- Phase 2F：per-key per-model 餘額追蹤 ----------
@app.get("/api/balances")
def api_balances(
    request: Request,
    provider: str = "",
    tier: str = "",
    page: int = 1,
    per_page: int = 10,
    _ctx=Depends(_require_scope("metrics:read")),
):
    """返回每 key 每模型嘅 rate limit 餘額，支援 provider/tier 篩選 + 分頁。"""
    owner_ids = list(db.owned_cred_ids(request.state.uid, False)) if request.state.role == "viewer" else None
    result = db.get_balances(
        provider_filter=provider,
        tier_filter=tier,
        page=page,
        per_page=per_page,
        owner_ids=owner_ids,
    )
    # 附上 credential 基本資訊（name, key_hint）用於前端卡片展示
    return result


@app.get("/api/balances/by-key/{key_id}")
def api_balance_by_key(key_id: int, request: Request, _ctx=Depends(_require_scope("metrics:read"))):
    """取某個 credential 全部模型餘額（帳戶卡片用）。#3d viewer 需 owns 該 key。"""
    if request.state.role == "viewer" and not _owns(key_id, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="無權讀取此 key 嘅餘額")
    return db.get_balances_by_key(key_id)


def _owns(cid: int, uid: int, role: str) -> bool:
    """admin 擁有全部；viewer 只擁有自己嘅 key。"""
    if role == "admin":
        return True
    with db._conn() as c:
        row = c.execute("SELECT owner_id FROM credentials WHERE id=?", (cid,)).fetchone()
    if not row:
        return False
    return row["owner_id"] == uid


def _scope_metrics_snapshot(snap: dict, owned_ids: set) -> dict:
    """Viewer-only：只留 owned key 嘅 metrics，重計聚合。latency_ms 保留全局（低敏感度）。"""
    owned_str = {str(i) for i in owned_ids}
    scoped = {k: v for k, v in snap.get("by_key", {}).items() if k in owned_str}
    total_requests = sum(v.get("requests", 0) for v in scoped.values())
    success_count = sum(v.get("success", 0) for v in scoped.values())
    failure_count = sum(v.get("failures", 0) for v in scoped.values())
    total_tokens = sum(v.get("total_tokens", 0) for v in scoped.values())
    prompt_tokens = sum(v.get("prompt_tokens", 0) for v in scoped.values())
    completion_tokens = sum(v.get("completion_tokens", 0) for v in scoped.values())
    requests_with_tokens = sum(v.get("requests_with_tokens", 0) for v in scoped.values())
    cost_usd = round(sum(v.get("cost_usd", 0) for v in scoped.values()), 6)
    by_provider: dict = {}
    for v in scoped.values():
        prov = v.get("provider", "")
        if not prov:
            continue
        b = by_provider.setdefault(prov, {"requests": 0, "success": 0, "failures": 0,
                                           "total_tokens": 0, "cost_usd": 0.0})
        b["requests"] += v.get("requests", 0)
        b["success"] += v.get("success", 0)
        b["failures"] += v.get("failures", 0)
        b["total_tokens"] += v.get("total_tokens", 0)
        b["cost_usd"] += v.get("cost_usd", 0)
    by_provider = {p: {**b, "cost_usd": round(b["cost_usd"], 6)} for p, b in by_provider.items()}
    snap["total_requests"] = total_requests
    snap["success_count"] = success_count
    snap["failure_count"] = failure_count
    snap["success_rate"] = round(success_count / total_requests, 4) if total_requests else 0.0
    snap["tokens"] = {
        "prompt": prompt_tokens,
        "completion": completion_tokens,
        "total": total_tokens,
        "requests_with_tokens": requests_with_tokens,
    }
    snap["cost_usd"] = cost_usd
    snap["by_key"] = scoped
    snap["by_provider"] = by_provider
    return snap


def _scope_budget_states(states: list, owned_ids: set) -> list:
    """Viewer-only：只留 owned key 嘅 budget。"""
    owned = set(owned_ids)
    return [s for s in states if s.get("key_id") in owned]


@app.get("/api/vault")
def api_vault_list(request: Request, q: str = "", dek: bytes = Depends(_auth)):
    is_admin = request.state.role == "admin"
    return {"items": db.list_creds(dek, q, viewer_id=request.state.uid, is_admin=is_admin)}


@app.post("/api/vault")
def api_vault_add(request: Request, req: CredReq, dek: bytes = Depends(_auth),
                  background: BackgroundTasks = None):
    # owner：admin 可指定 owner_id，否則歸自己
    if request.state.role == "admin" and req.owner_id is not None:
        owner = req.owner_id
    else:
        owner = request.state.uid
    cid = db.add_cred(dek, req.name, req.category, req.tags, req.secret, req.expiry,
                     req.provider, req.models, owner_id=owner,
                     priority=req.priority, weight=req.weight,
                     endpoint_base_url=req.endpoint_base_url, pricing_json=req.pricing_json)
    engine.refresh_pool(dek)
    # 背景自動 discover（唔卡 API；失敗照寫 discovered_at）
    background.add_task(_safe_discover, dek, cid)
    return {"id": cid}


def _safe_discover(dek: bytes, cid: int) -> None:
    """BackgroundTasks 包裝：db.discover_cred 唔 raise，但萬一都包到唔炸 caller。"""
    try:
        db.discover_cred(dek, cid)
    except Exception:
        pass


@app.post("/api/vault/{cid}/discover")
def api_vault_discover(request: Request, cid: int, dek: bytes = Depends(_auth)):
    """人手 trigger endpoint discovery：decrypt secret → probe upstream → 寫返 DB。
    Returns：discover result dict {ok, kind, models, latency_ms, provider_label, error?, discovered_at}。
    """
    if not _owns(cid, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="唔係你嘅 key")
    return db.discover_cred(dek, cid)


class ValidateReq(BaseModel):
    """Pre-save 驗證用：未存檔嘅 key + endpoint。
    cid 可選：existing credential 編輯模式傳入，咁「測試」掣會順便寫入
    discovered_models（唔使撳第二次「偵測」）。冇 cid（新增 key）就唔寫 DB。"""
    secret: str = ""
    endpoint: str = ""        # 用家提供嘅 API Base URL（寫唔寫 /v1 都得）
    provider: str = "openai"
    model: str = ""           # 可選：指定用邊個 model 做驗證；唔填＝自動試頭幾個
    cid: Optional[int] = None  # 可選：existing credential id；有就寫 discovered_models


@app.post("/api/vault/validate")
def api_vault_validate(request: Request, req: ValidateReq, dek: bytes = Depends(_auth)):
    """Pre-save 驗證：用家提供 secret + endpoint → 直接 probe upstream，證明 key 200 + 拉真·模型列表。

    用途：「新增 Key」modal 撳「測試」時先驗 key 掂唔掂、同埋拉到該帳號真正用得到嘅 model id。
    特性：
      - **唔寫 DB、唔需要 cid**（未存檔都可以測）
      - **endpoint 正規化**：用家填 `.../v1` 都唔會變 `/v1/v1/models`
      - **trust_env=False**：避開 local HTTP_PROXY 陷阱（KeyRelay 一貫做法）
      - **verify=VERIFY_UPSTREAM_TLS**：符合 SECURITY.md T7
    回傳：{ok, status, url, latency_ms, models[], error}
    """
    import time as _time
    import httpx as _httpx
    import server.config as _cfg

    secret = (req.secret or "").strip()
    if not secret:
        return {"ok": False, "status": None, "url": "", "error": "請填 API Key / Token", "models": []}

    endpoint = (req.endpoint or "").strip().rstrip("/")
    if not endpoint:
        # 冇填 endpoint → 用 provider 預設（同 discover_cred 一致）
        prov = (req.provider or "openai").lower()
        endpoint = (_cfg.ANTHROPIC_BASE_URL if prov == "anthropic" else _cfg.OPENAI_BASE_URL).rstrip("/")
    # 正規化：剝走結尾 /v1（下面會自己 append /v1/models）
    base = endpoint[:-3] if endpoint.endswith("/v1") else endpoint

    # ---- Step 1：GET /v1/models 拎模型清單 ----
    # ⚠️ 實測陷阱：NVIDIA 嘅 /v1/models 係「公開目錄」，壞 key 一樣返 200（2026-08-28 實測）。
    #    所以「/models 200」只證明 endpoint 通，**唔證明 key 有效**。真正驗 key 要靠 Step 2。
    url = base + "/v1/models"
    headers = {"User-Agent": "KeyRelay/validate", "Authorization": f"Bearer {secret}"}
    t0 = _time.monotonic()
    models_status, models, models_err = None, [], ""
    try:
        with _httpx.Client(trust_env=False, timeout=8.0, follow_redirects=False,
                           verify=_cfg.VERIFY_UPSTREAM_TLS) as cli:
            r = cli.get(url, headers=headers)
            models_status = r.status_code
            if r.status_code == 200:
                try:
                    payload = r.json()
                    data = payload.get("data", []) if isinstance(payload, dict) else []
                    models = [m["id"] for m in data if isinstance(m, dict) and m.get("id")]
                except Exception:
                    models_err = "回應唔係 JSON（endpoint 可能唔係 OpenAI-compatible）"
            else:
                models_err = f"/v1/models 返 {r.status_code}"
    except _httpx.HTTPError as e:
        models_err = f"連唔到：{type(e).__name__}"

    # ---- 寫入 discovered_models（得 existing cid 先寫；pre-save 測試唔寫）----
    # 「測試」掣同「偵測」掣一樣持久化 model 清單 → 用家唔使撳兩次。
    # models 空（e.g. anthropic /v1/models 無清單）就唔寫，避免清走既有 discovery。
    if req.cid is not None and models:
        try:
            if _owns(req.cid, request.state.uid, request.state.role):
                db.write_cred_discovered_models(req.cid, models)
        except Exception:
            pass  # validate 唔可以因為 persist 失敗而炸 caller

    # ---- Step 2：auth probe —— POST /v1/chat/completions（先至真正證到 key 有冇效）----
    # 實測（NVIDIA）：真 key → 200；壞 key → 403 "Authorization failed"。
    # max_tokens=1 令成本／latency 極低，但足以分辨 401/403（key 錯）vs 200（key 掂）。
    chat_url = base + "/v1/chat/completions"
    candidates = [req.model] if (req.model or "").strip() else (models[:6] or [])
    verified_model, auth_status, auth_err = "", None, ""
    key_authenticated = False   # key 認證到（200，或 NVIDIA「not found for account」＝認到 account）
    key_rejected = False        # 見到 401/403 → key 一定錯
    for cand in candidates:
        if not cand:
            continue
        body = {"model": cand, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
        try:
            with _httpx.Client(trust_env=False, timeout=20.0, follow_redirects=False,
                               verify=_cfg.VERIFY_UPSTREAM_TLS) as cli:
                rc = cli.post(chat_url, headers={**headers, "Content-Type": "application/json"}, json=body)
            auth_status = rc.status_code
        except _httpx.HTTPError as e:
            auth_status, auth_err = None, f"連唔到：{type(e).__name__}"
            continue
        if auth_status == 200:
            verified_model = cand
            key_authenticated = True
            auth_err = ""
            break
        detail = ""
        try:
            j = rc.json()
            if isinstance(j, dict):
                detail = j.get("detail") or ""
                if not detail and isinstance(j.get("error"), dict):
                    detail = j["error"].get("message", "")
        except Exception:
            detail = (rc.text or "")[:200]
        if auth_status in (401, 403):
            # 401/403 = key 一定錯，唔使再試其餘 candidates
            key_rejected = True
            auth_err = f"HTTP {auth_status}" + (f" — {detail}" if detail else "")
            break
        if auth_status == 404 and "account" in (detail or "").lower():
            # NVIDIA：認到 account 但 model 唔屬佢 → 反面證明 key 本身係認證到嘅
            key_authenticated = True
            continue
        if not auth_err:
            auth_err = f"HTTP {auth_status}" + (f" — {detail}" if detail else "")

    latency_ms = round((_time.monotonic() - t0) * 1000, 1)
    ok = bool(verified_model)                       # 有 model 實測 200 先算「完全成功」
    key_valid = key_authenticated and not key_rejected
    if ok:
        error = ""
    elif key_rejected:
        error = auth_err or "key 無效"
    elif key_valid:
        error = ("key 已認證（認到 account），但試過嘅 model 都唔屬呢個 account —— "
                 "請喺模型清單揀返個你帳號有嘅 model 再測")
    else:
        error = auth_err or models_err or "驗證失敗"
    return {
        "ok": ok,
        "key_valid": key_valid,       # key 係咪有效（唔一定有實測到 200 嘅 model）
        "status": auth_status,        # 200 = 實測證明（最強證據）
        "models_status": models_status,
        "url": chat_url,
        "models_url": url,
        "latency_ms": latency_ms,
        "models": models,
        "verified_model": verified_model,   # 邊個 model 經實測證實可用
        "error": error,
    }


@app.get("/api/providers/pricing-catalog")
def api_pricing_catalog():
    """返 router.MODEL_CAPABILITIES 嘅 snapshot（UI 用嚟填 pricing override / 顯示參考定價）。
    公開 endpoint（無敏感資料），但一樣要過 origin_guard。
    """
    from .proxy import router as _router
    out = []
    for model, cap in sorted(_router.MODEL_CAPABILITIES.items()):
        out.append({
            "model": model,
            "input_per_1k": float(cap.get("input_cost", 0.0)),
            "output_per_1k": float(cap.get("output_cost", 0.0)),
            "providers": list(cap.get("providers", [])),
        })
    return {"models": out}


# Phase 3.1：比價（price comparison）
# 用家輸入 prompt_tokens + completion_tokens → 計算每個 model 嘅 est_cost（USD），
# 由 MODEL_CAPABILITIES 攞 pricing + Metrics 物件攞即時 latency（in-memory，server-uptime-since-unlock）。
# Sort by cost ASC default；前端可切 latency。
#
# 安全：純 metadata endpoint，加 _require_scope 守門（metrics:read）；不過 DEC。
# 不入 _PREAUTH_PATHS（呢個係「消費」資料嘅 endpoint，需要 human/service token + 解 vault）。
@app.get("/api/price-compare")
def api_price_compare(prompt_tokens: int = 1000, completion_tokens: int = 500,
                      _ctx=Depends(_require_scope("metrics:read"))):
    """Phase 3.1 比價：對 MODEL_CAPABILITIES 入面每個 model 計 est_cost = pt/1K*in + ct/1K*out。
    latency_avg_ms 由 in-memory Metrics 攞（global avg，per-provider latency 暫時未追蹤）。
    cheapest = cost 最低 model id；fastest = in-memory by_provider 流量最高（proxy）。
    """
    from .proxy import router as _router
    pt = max(0, int(prompt_tokens))
    ct = max(0, int(completion_tokens))
    models_out = []
    for model_id, cap in sorted(_router.MODEL_CAPABILITIES.items()):
        if model_id == "auto":
            continue
        in_cost = float(cap.get("input_cost", 0.0))
        out_cost = float(cap.get("output_cost", 0.0))
        est_cost = (pt / 1000.0) * in_cost + (ct / 1000.0) * out_cost
        models_out.append({
            "id": model_id,
            "input_per_1k": in_cost,
            "output_per_1k": out_cost,
            "est_cost": round(est_cost, 8),
            "providers": list(cap.get("providers", [])),
            "context": int(cap.get("context", 0)),
            "latency_avg_ms": _model_latency_avg(model_id),
        })
    models_out.sort(key=lambda m: (m["est_cost"], m["id"]))
    cheapest = models_out[0]["id"] if models_out else None
    fastest = _fastest_provider_from_metrics()
    return {
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "models": models_out,
        "cheapest": cheapest,
        "fastest": fastest,
    }


def _model_latency_avg(model_id: str) -> float | None:
    """攞 in-memory Metrics latency avg（global；per-model 暫時未追蹤）。
    未實測過 → None。
    """
    try:
        from .proxy import metrics as _m
        snap = _m.metrics.snapshot()
        avg = (snap.get("latency_ms") or {}).get("avg")
        return float(avg) if avg else None
    except Exception:
        return None


def _fastest_provider_from_metrics() -> str | None:
    """In-memory by_provider 流量最高 = 「最多數據」嘅 proxy；per-provider latency
    暫時 Metrics 唔分。Future: 加 per-provider latency histogram。
    """
    try:
        from .proxy import metrics as _m
        snap = _m.metrics.snapshot()
        per_provider = snap.get("by_provider", {})
        cands = [(p, v.get("requests", 0)) for p, v in per_provider.items() if v.get("requests", 0) > 0]
        if not cands:
            return None
        cands.sort(key=lambda x: -x[1])
        return cands[0][0]
    except Exception:
        return None



@app.get("/api/vault/{cid}/secret")
def api_vault_secret(request: Request, cid: int, dek: bytes = Depends(_auth)):
    if not _owns(cid, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="唔係你嘅 key")
    try:
        return {"secret": db.get_secret(dek, cid)}
    except LookupError:
        raise HTTPException(status_code=404, detail="搵唔到")


@app.get("/api/vault/{cid}")
def api_vault_get(request: Request, cid: int, dek: bytes = Depends(_auth)):
    if not _owns(cid, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="唔係你嘅 key")
    cred = db.get_cred(cid)
    if not cred:
        raise HTTPException(status_code=404, detail="搵唔到")
    return dict(cred)


@app.put("/api/vault/{cid}")
def api_vault_update(request: Request, cid: int, req: CredReq, dek: bytes = Depends(_auth),
                     background: BackgroundTasks = None):
    if not _owns(cid, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="唔係你嘅 key")
    secret = req.secret
    if not secret:
        # 編輯時留空 secret = 保留原有
        try:
            secret = db.get_secret(dek, cid)
        except LookupError:
            raise HTTPException(status_code=404, detail="搵唔到")
    owner = req.owner_id if (request.state.role == "admin" and req.owner_id is not None) else None
    db.update_cred(dek, cid, req.name, req.category, req.tags, secret, req.expiry,
                   req.provider, req.models, owner_id=owner,
                   priority=req.priority, weight=req.weight,
                   endpoint_base_url=req.endpoint_base_url, pricing_json=req.pricing_json)
    engine.refresh_pool(dek)
    # endpoint_base_url / provider / secret 有改 → 重新 discover
    if background is not None:
        background.add_task(_safe_discover, dek, cid)
    return {"ok": True}


class CredRoutingReq(BaseModel):
    priority: Optional[int] = None
    weight: Optional[int] = None


@app.patch("/api/vault/{cid}")
def api_vault_routing_update(request: Request, cid: int, req: CredRoutingReq, dek: bytes = Depends(_auth),
                             background: BackgroundTasks = None):
    """只改路由相關欄（priority / weight），唔掂 name/secret/models 等其他欄位。
    專畀 dashboard「憑證庫」嘅即時編輯，避免 require 全 CredReq 而掟走其他值。"""
    if not _owns(cid, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="唔係你嘅 key")
    if req.priority is None and req.weight is None:
        raise HTTPException(status_code=400, detail="priority / weight 至少要改一項")
    if req.priority is not None and req.priority < 0:
        raise HTTPException(status_code=400, detail="priority 唔可以負數")
    if req.weight is not None and req.weight < 1:
        raise HTTPException(status_code=400, detail="weight 最少 1")
    db.set_cred_routing(cid, req.priority, req.weight)
    engine.refresh_pool(dek)
    if background is not None:
        background.add_task(_safe_discover, dek, cid)
    return {"ok": True, "priority": req.priority, "weight": req.weight}


@app.delete("/api/vault/{cid}")
def api_vault_delete(request: Request, cid: int, dek: bytes = Depends(_auth)):
    if not _owns(cid, request.state.uid, request.state.role):
        raise HTTPException(status_code=403, detail="唔係你嘅 key")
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


# ---------------- B4 · WebDAV 加密備份（默認關、用家自配）----------------
# 全部 admin + 人類專用（_require_admin）：備份含 enc_dek，絕對唔可以畀 viewer / service token 掂。
@app.get("/api/backup/webdav/status")
def api_webdav_backup_status(_admin=Depends(_require_admin)):
    """設定狀態。只返元數據——**唔會**洩漏 password / passphrase / 任何密文。"""
    return _backup.config_status()


class WebdavRestoreReq(BaseModel):
    name: str
    confirm: bool = False
    passphrase: Optional[str] = None      # 缺省用 KEYRELAY_BACKUP_PASSPHRASE


@app.post("/api/backup/webdav/run")
def api_webdav_backup_run(_admin=Depends(_require_admin)):
    """手動觸發一次加密備份：export → encrypt(AES-256-GCM) → upload → prune 舊檔。"""
    try:
        return _backup.run_backup()
    except _backup.BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/backup/webdav/list")
def api_webdav_backup_list(_admin=Depends(_require_admin)):
    """列出遠端 .krb 備份（PROPFIND）。"""
    try:
        return {"backups": _backup.list_remote()}
    except _backup.BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/backup/webdav/restore")
def api_webdav_backup_restore(req: WebdavRestoreReq, _admin=Depends(_require_admin)):
    """由遠端備份還原。**會清空現有全部憑證**並以備份覆蓋，所以必須 confirm=true。"""
    try:
        return _backup.restore_from_remote(req.name, passphrase=req.passphrase,
                                           confirm=req.confirm)
    except _backup.BackupError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------- Agent Management（PRD §3 1.8 IDE 連接狀態）----------------
def _agent_status(a: dict) -> str:
    """Phase 1 粗分：綁咗存在嘅 credential → configured；否則 pending。
    精確「connected」（per-agent 歸因）留 Phase 2 加 X-KeyRelay-Agent header。"""
    cid = a.get("credential_id")
    if cid is None:
        return "pending"
    with db._conn() as c:
        row = c.execute("SELECT id FROM credentials WHERE id=?", (cid,)).fetchone()
    return "configured" if row else "pending"


# Phase 2 精細狀態（已掃描）優先；未掃描（預設 pending/configured）先粗分
_FINE_STATUSES = ("connected", "degraded", "error", "misconfigured")


def _effective_status(a: dict) -> str:
    """列表/詳情用：若已掃描出精細狀態就返佢，否則粗分。"""
    s = a.get("status")
    if s in _FINE_STATUSES:
        return s
    return _agent_status(a)


def _probe_agent(a: dict) -> dict:
    """Phase 2 自動掃描：對 agent 嘅 api_base_url 做真·連通性探測。

    - 冇 / 唔合法 URL → misconfigured
    - 收到 HTTP 回應 → connected（host 在，401/403 都當 reachable）
    - 5xx / 其他 4xx → degraded
    - 連唔到 / timeout → error
    """
    base = (a.get("api_base_url") or "").strip()
    if not base:
        return {"status": "misconfigured", "latency_ms": None, "detail": "未配置 API Base URL"}
    if not base.startswith(("http://", "https://")):
        return {"status": "misconfigured", "latency_ms": None, "detail": "API Base URL 必須係 http(s)://"}
    try:
        with httpx.Client(trust_env=False, timeout=3.0, follow_redirects=False) as cli:
            t0 = time.monotonic()
            r = cli.get(base)
            latency = round((time.monotonic() - t0) * 1000, 1)
        code = r.status_code
        if code >= 500:
            return {"status": "degraded", "latency_ms": latency, "detail": f"upstream 返 {code}"}
        if code in (401, 403):
            return {"status": "connected", "latency_ms": latency, "detail": f"reachable（{code}，需要 auth）"}
        if code >= 400:
            return {"status": "degraded", "latency_ms": latency, "detail": f"upstream 返 {code}"}
        return {"status": "connected", "latency_ms": latency, "detail": f"OK（{code}）"}
    except httpx.TimeoutException:
        return {"status": "error", "latency_ms": None, "detail": "探測超時 (3s)"}
    except httpx.HTTPError as e:
        return {"status": "error", "latency_ms": None, "detail": f"連接失敗: {type(e).__name__}"}


def _discover_agent_models(base: str) -> list | None:
    """Phase 2.5：best-effort 發現 agent 支援嘅 model（GET {base}/v1/models）。
    成功返 model id 清單；URL 唔合法 / 非 200 / 解碼失敗 → None（代表「冇試」）。"""
    base = (base or "").strip()
    if not base.startswith(("http://", "https://")):
        return None
    try:
        with httpx.Client(trust_env=False, timeout=3.0, follow_redirects=False) as cli:
            r = cli.get(base.rstrip("/") + "/v1/models")
        if r.status_code != 200:
            return None
        payload = r.json()
        data = payload.get("data", []) if isinstance(payload, dict) else []
        return [m["id"] for m in data if isinstance(m, dict) and m.get("id")]
    except Exception:
        return None


def run_agent_scan_once() -> dict:
    """Phase 2.5：掃描全部 agent 連接狀態 + best-effort 發現模型，持久化結果並返 summary。
    手動端點 /api/agents/scan 同排程 loop 都 call 呢個，避免重複邏輯。"""
    import json as _json
    agents = db.list_agents()
    results = []
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for a in agents:
        a = dict(a)
        probe = _probe_agent(a)
        discovered = None
        if probe["status"] in ("connected", "degraded"):
            discovered = _discover_agent_models(a.get("api_base_url", ""))
        fields = {"status": probe["status"], "last_seen": now}
        if discovered is not None:
            fields["discovered_models"] = _json.dumps(discovered, ensure_ascii=False)
        try:
            db.update_agent(a["id"], **fields)
        except Exception:
            pass
        results.append({
            "id": a["id"], "name": a["name"], "status": probe["status"],
            "latency_ms": probe["latency_ms"], "detail": probe["detail"],
            "last_seen": now, "discovered_models": discovered,
        })
    return {"agents": results, "scanned_at": now}


# ---------------- B6 · Agent 掃描排程成熟度 ----------------
# 對真碼核對發現舊碼兩個問題：
#   1. scan-status 用 `'_last_agent_scan' in dir()` —— dir() 無參數**淨列 local scope**，
#      而 _last_agent_scan 係 module global → 恆 False → last_scanned_at 永遠返 0
#      （明明掃過都話未掃過）。
#   2. _agent_scan_loop 失敗之後照 update _last_agent_scan → last_scanned_at 呃人（失敗當成功）。
# 所以加呢層「guarded」：並發保護 + 如實記結果 + 失敗指數退避，排程同手動共用。
_agent_scan_lock = threading.Lock()
_agent_scan_state = {
    "running": False,
    "last_attempt_at": 0.0,
    "last_success_at": 0.0,
    "last_duration_ms": 0,
    "last_error": None,
    "consecutive_failures": 0,
    "last_summary": None,
    "last_scanned_by": None,          # "scheduler" / "manual"
}


def _summarise_scan(res: dict) -> dict:
    """掃描結果 → 各狀態計數（畀 scan-status 睇健康度）。"""
    out = {"total": 0, "connected": 0, "degraded": 0, "error": 0, "misconfigured": 0}
    for a in (res or {}).get("agents") or []:
        out["total"] += 1
        st = a.get("status")
        if st in out:
            out[st] += 1
    return out


def _next_scan_delay() -> float:
    """連續失敗 → 指數退避（上限 10 分鐘）；成功就恢復正常間隔。"""
    base = max(1.0, config.AGENT_SCAN_INTERVAL)
    fails = _agent_scan_state["consecutive_failures"]
    if fails <= 0:
        return base
    return min(base * (2 ** min(fails, 6)), 600.0)


def run_agent_scan_guarded(source: str = "scheduler") -> dict:
    """包住 run_agent_scan_once：並發保護 + 記結果 + 失敗計數（排程同手動共用）。

    拎唔到 lock（上一次掃描仲未完）→ 返 skipped，唔會疊住掃。
    """
    if not _agent_scan_lock.acquire(blocking=False):
        return {"skipped": True, "reason": "上一次掃描仲未完", "running": True}
    started = time.time()
    _agent_scan_state.update({"running": True, "last_attempt_at": started,
                              "last_scanned_by": source})
    try:
        res = run_agent_scan_once()
    except Exception as e:                    # noqa: BLE001 — 如實記低，交畀 caller 決定點處理
        _agent_scan_state["last_error"] = str(e)
        _agent_scan_state["consecutive_failures"] += 1
        _agent_scan_state["last_duration_ms"] = int((time.time() - started) * 1000)
        raise
    finally:
        _agent_scan_state["running"] = False
        _agent_scan_lock.release()
    dur = int((time.time() - started) * 1000)
    summary = _summarise_scan(res)
    _agent_scan_state.update({
        "last_error": None, "consecutive_failures": 0,
        "last_success_at": time.time(), "last_duration_ms": dur,
        "last_summary": summary,
    })
    return {**res, "scanned_by": source, "duration_ms": dur, "summary": summary}


@app.get("/api/agents")
def api_agents_list(_ctx=Depends(_require_scope("agents:read"))):
    agents = db.list_agents()
    for a in agents:
        a["status"] = _effective_status(a)
    return {"agents": agents}


@app.get("/api/agents/scan")
def api_agents_scan(dek: bytes = Depends(_auth)):
    """Phase 2.5 自動掃描：連通性探測 + 發現模型；手動觸發。
    必須註冊喺 /api/agents/{aid} 之前，否則 'scan' 會被當 int 路徑參數 → 422。

    B6：改行 guarded 版本——同排程共用 lock（唔會疊住掃），
    而且手動掃描都會更新 scan-status（舊碼手動掃唔會 update last_scanned_at）。
    """
    return run_agent_scan_guarded("manual")


@app.get("/api/agents/scan-status")
def api_agents_scan_status(dek: bytes = Depends(_auth)):
    """掃描排程成熟度狀態（B6）：成功/嘗試時間、耗時、錯誤、連續失敗、退避、並發保護。

    修好舊 bug：原本 `'_last_agent_scan' in dir()` 永遠係 False
    （`dir()` 無參數淨列 **local scope**，而 _last_agent_scan 係 module global）
    → `last_scanned_at` 恆返 0，掃過都話未掃過。
    """
    st = _agent_scan_state
    return {
        "enabled": config.AGENT_SCAN_ENABLED,
        "scan_interval": config.AGENT_SCAN_INTERVAL,
        "running": st["running"],
        "scanner_alive": _agent_scan_task is not None and not _agent_scan_task.done(),
        "last_scanned_at": st["last_success_at"],     # 只記成功（失敗唔會假扮掃過）
        "last_attempt_at": st["last_attempt_at"],
        "last_duration_ms": st["last_duration_ms"],
        "last_error": st["last_error"],
        "consecutive_failures": st["consecutive_failures"],
        "next_delay": _next_scan_delay(),
        "last_scanned_by": st["last_scanned_by"],
        "summary": st["last_summary"],
    }


@app.post("/api/agents")
def api_agents_create(req: AgentReq, request: Request, dek: bytes = Depends(_auth)):
    if req.type not in ("codex", "claude_code", "opencode", "custom"):
        raise HTTPException(status_code=400, detail="type 必須係 codex / claude_code / opencode / custom")
    if req.credential_id is not None:
        with db._conn() as c:
            row = c.execute("SELECT owner_id FROM credentials WHERE id=?", (req.credential_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="credential 唔存在")
        if request.state.role != "admin" and row["owner_id"] not in (None, request.state.uid):
            raise HTTPException(status_code=403, detail="唔係你嘅 credential")
    cid = db.add_agent(req.name, req.type, req.api_base_url, req.config_path, req.credential_id)
    return {"id": cid}


@app.get("/api/agents/{aid}")
def api_agents_get(aid: int, dek: bytes = Depends(_auth)):
    a = db.get_agent(aid)
    if not a:
        raise HTTPException(status_code=404, detail="agent 唔存在")
    a = dict(a)
    a["status"] = _effective_status(a)
    return {"agent": a}


@app.patch("/api/agents/{aid}")
def api_agents_patch(aid: int, req: AgentReq, dek: bytes = Depends(_auth)):
    a = db.get_agent(aid)
    if not a:
        raise HTTPException(status_code=404, detail="agent 唔存在")
    fields = req.model_dump(exclude_unset=True)
    if "type" in fields and fields["type"] not in ("codex", "claude_code", "opencode", "custom"):
        raise HTTPException(status_code=400, detail="type 唔合法")
    db.update_agent(aid, **fields)
    return {"ok": True}


@app.delete("/api/agents/{aid}")
def api_agents_delete(aid: int, dek: bytes = Depends(_auth)):
    if not db.get_agent(aid):
        raise HTTPException(status_code=404, detail="agent 唔存在")
    db.delete_agent(aid)
    return {"ok": True}


@app.get("/api/agents/{aid}/status")
def api_agents_status(aid: int, dek: bytes = Depends(_auth)):
    a = db.get_agent(aid)
    if not a:
        raise HTTPException(status_code=404, detail="agent 唔存在")
    a = dict(a)
    return {"id": aid, "status": _effective_status(a), "last_seen": a.get("last_seen")}


# ---------- agents per-agent token（Phase 2 後段：per-agent 歸因）----------
@app.post("/api/agents/{aid}/token")
def api_agent_token_rotate(aid: int, dek: bytes = Depends(_auth)):
    """生成 / 輪換 per-agent token，plaintext 只顯一次（hash 落 DB，唔存明文）。"""
    if not db.get_agent(aid):
        raise HTTPException(status_code=404, detail="agent 唔存在")
    plaintext, _h = db.rotate_agent_token(aid)
    return {"agent_id": aid, "proxy_token": plaintext}


@app.delete("/api/agents/{aid}/token")
def api_agent_token_revoke(aid: int, dek: bytes = Depends(_auth)):
    """撤銷 per-agent token（即時生效：清 hash + 清 in-memory map）。"""
    if not db.get_agent(aid):
        raise HTTPException(status_code=404, detail="agent 唔存在")
    db.clear_agent_token(aid)
    return {"agent_id": aid, "ok": True}


@app.get("/api/agents/{aid}/token/status")
def api_agent_token_status(aid: int, dek: bytes = Depends(_auth)):
    if not db.get_agent(aid):
        raise HTTPException(status_code=404, detail="agent 唔存在")
    return {"agent_id": aid, "exists": db.get_agent_token_hash(aid) is not None}


@app.get("/api/agents/{aid}/model-list")
def api_agent_model_list(aid: int, dek: bytes = Depends(_auth)):
    """回傳 agent 已發現模型列表。"""
    a = db.get_agent(aid)
    if not a:
        raise HTTPException(status_code=404, detail="agent 唔存在")
    models = json.loads(a.get("discovered_models") or "[]")
    return {"agent_id": aid, "name": a.get("name"), "models": models, "count": len(models)}


@app.get("/api/agents/health-overview")
def api_agents_health_overview(dek: bytes = Depends(_auth)):
    """回储所有 agent 健康概覽：連接狀態、最後檢查時間、掃描狀態。"""
    agents = db.list_agents_with_status()
    total = len(agents)
    healthy = sum(1 for a in agents if a["status"] in ("connected", "degraded"))
    offline = sum(1 for a in agents if a["status"] == "offline")
    pending = sum(1 for a in agents if a["status"] == "pending")
    return {
        "total": total,
        "healthy": healthy,
        "offline": offline,
        "pending": pending,
        "agents": agents
    }


# ---------- events（Phase 3）----------
@app.get("/api/events")
def api_events(limit: int = 50, offset: int = 0,
 type: str = Query(None), key_id: int = Query(None),
 provider: str = Query(None), dek: bytes = Depends(_auth)):
 return {"events": db.list_events(limit=limit, offset=offset,
 event_type=type, key_id=key_id, provider=provider)}


@app.get("/api/search")
def api_search(q: str = "", type: str = "all",
 limit: int = 20, offset: int = 0,
 dek: bytes = Depends(_auth)):
 return db.search(q=q.strip(), type_=type.lower().strip(),
 limit=limit, offset=offset)


@app.get("/api/trends")
def api_trends(window: str = "24h", dek: bytes = Depends(_auth)):
    return db.get_trends(window=window)


@app.get("/api/export")
def api_export(type: str = "events", format: str = "csv",
 dek: bytes = Depends(_auth)):
 if type == "metrics":
     data = db.export_metrics()
 elif type == "events":
     data = db.export_events()
 else:
     raise HTTPException(status_code=400, detail="type 要用 events 或 metrics")
 if format != "csv":
     raise HTTPException(status_code=400, detail="format 暫時只有 csv")
 from fastapi.responses import PlainTextResponse
 return PlainTextResponse(content=data, media_type="text/csv")


@app.post("/api/metrics/snapshot")
def api_metrics_snapshot(_ctx=Depends(_require_scope("metrics:write"))):
    """Manual trigger: persist current in-memory metrics snapshot."""
    from .proxy import engine as _engine
    _engine.take_snapshot()
    return {"ok": True}


@app.get("/api/metrics/history")
def api_metrics_history(
    request: Request,
    window: str = "7d",
    granularity: str = "daily",
    dek: bytes = Depends(_auth),
):
    """Return persisted metrics history rows (metrics_snapshots table). #3d viewer 按 owner 過濾。"""
    if granularity not in ("hourly", "daily"):
        raise HTTPException(400, "granularity 要用 hourly 或 daily")
    if window not in ("24h", "7d", "30d"):
        raise HTTPException(400, "window 要用 24h / 7d / 30d")
    owner_ids = list(db.owned_cred_ids(request.state.uid, False)) if request.state.role == "viewer" else None
    return db.get_metrics_history(window=window, granularity=granularity, owner_ids=owner_ids)


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles that adds Cache-Control: no-cache so the dashboard is never
    served from a stale browser cache after a UI update (prevents 'UI didn't change')."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


app.mount("/", NoCacheStaticFiles(directory=config.STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level=config.LOG_LEVEL)

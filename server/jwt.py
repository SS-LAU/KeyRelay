"""KeyRelay JWT（Phase 2D-1）— HS256 自簽，唔靠外部依賴。

職責：
- create(claims) → token string（sub=user_id, role, exp）
- verify(token)  → claims dict 或 raise
- secret 嚟自 vault_meta 'jwt_secret'（setup 時生成，落碟）
JWT 取代舊 session token 做 UI/API 認證；proxy token（/v1/*）係另一回事，唔變。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Optional

# Phase 2D-2：revoked jti 黑名單（記憶體，開機時由 db 載入；配合 db revoked_jti 表做持久化）
_REVOKED_JTI: set = set()


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _ub64u(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(header_b64: str, payload_b64: str, secret: bytes) -> str:
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return _b64u(sig)


def _verify_sig(header_b64: str, payload_b64: str, sig_b64: str, secret: bytes) -> bool:
    expected = _sign(header_b64, payload_b64, secret)
    try:
        return hmac.compare_digest(expected, sig_b64)
    except Exception:
        return False


def create(claims: dict, secret: str, ttl_seconds: int = 12 * 60 * 60) -> str:
    """簽發 JWT。claims 會加 iat / exp / jti。

    jti 用 secrets.token_hex(8) 生成，令每個 token 唯一：即使同秒 mint（iat/exp 相同）
    都唔會 byte-identical，方便日後做 token revoke / 區分登入實例。
    """
    header = {"alg": "HS256", "typ": "JWT"}
    now = int(time.time())
    payload = dict(claims)
    payload["iat"] = now
    payload["exp"] = now + ttl_seconds
    payload["jti"] = secrets.token_hex(8)
    h = _b64u(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p = _b64u(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _sign(h, p, secret.encode("utf-8"))
    return f"{h}.{p}.{sig}"


def verify(token: str, secret: str) -> dict:
    """驗證 JWT，過期 / 簽名錯 → raise ValueError。成功返 payload dict。"""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("malformed jwt")
    h, p, sig = parts
    if not _verify_sig(h, p, sig, secret.encode("utf-8")):
        raise ValueError("bad signature")
    payload = json.loads(_ub64u(p).decode("utf-8"))
    if "exp" in payload and int(time.time()) > int(payload["exp"]):
        raise ValueError("expired")
    if _is_revoked(payload):
        raise ValueError("revoked")
    return payload


def _is_revoked(payload: dict) -> bool:
    """jti 黑名單 + per-user/all epoch：revoked token 一律當無效。"""
    jti = payload.get("jti")
    if jti and jti in _REVOKED_JTI:
        return True
    from . import db
    iat = int(payload.get("iat", 0))
    all_epoch = db.get_revoked_epoch("all")
    if all_epoch and iat < all_epoch:
        return True
    sub = payload.get("sub")
    if sub is not None:
        user_epoch = db.get_revoked_epoch("user", int(sub))
        if user_epoch and iat < user_epoch:
            return True
    return False


def revoke_jti(jti: str, exp: int = None):
    """廢單一 token（自己 logout / admin 踢特定 session）。"""
    from . import db
    db.revoke_jti(jti, exp)
    _REVOKED_JTI.add(jti)


def is_jti_revoked(jti: str) -> bool:
    return jti in _REVOKED_JTI


def load_revoked():
    """開機時由 db 載入黑名單入記憶體。"""
    from . import db
    _REVOKED_JTI.update(db.load_revoked_jtis())


def get_secret() -> str:
    """從 vault_meta 攞 jwt_secret（setup 時生成）。"""
    from . import db
    s = db.meta_get("jwt_secret")
    if not s:
        raise RuntimeError("jwt_secret 未初始化（vault 未 setup）")
    return s

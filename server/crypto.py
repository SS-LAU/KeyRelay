"""KeyRelay 鑰驛 — 加密原語。

信封加密模型：
  Master Password --Argon2id--> KEK
  KEK --AES-256-GCM--> 加密 DEK（只 DEK 落碟，KEK 唔留）
  DEK --AES-256-GCM--> 加密每條 credential 嘅 secret
換密碼時只係用新 KEK 重包 DEK，唔使重加密每條 key。
"""
import os
import hmac
import base64
import hashlib
import secrets
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from argon2 import low_level
from argon2.low_level import Type

from . import config


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.b64decode(s)


def derive_kek(secret: bytes, salt: bytes) -> bytes:
    """Argon2id(secret, salt) -> 32-byte KEK。secret 可以係 password 或 recovery key。"""
    return low_level.hash_secret_raw(
        secret=secret,
        salt=salt,
        time_cost=config.ARGON_TIME_COST,
        memory_cost=config.ARGON_MEM_COST,
        parallelism=config.ARGON_PARALLELISM,
        hash_len=config.ARGON_HASH_LEN,
        type=Type.ID,
        version=low_level.ARGON2_VERSION,
    )


def gen_salt() -> bytes:
    return os.urandom(config.ARGON_SALT_LEN)


def gen_dek() -> bytes:
    return os.urandom(32)


def aead_encrypt(plaintext: bytes, key: bytes) -> dict:
    """回傳 {nonce, ct} base64 字典。"""
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return {"nonce": _b64(nonce), "ct": _b64(ct)}


def aead_decrypt(bundle: dict, key: bytes) -> bytes:
    nonce = _unb64(bundle["nonce"])
    ct = _unb64(bundle["ct"])
    return AESGCM(key).decrypt(nonce, ct, None)


def gen_recovery_key() -> str:
    """12 bytes -> 16 位 base32 -> 4 組 4 碼，例如 RK-7QX2-9FMA-4TBL-K8WN。"""
    raw = secrets.token_bytes(10)
    b32 = base64.b32encode(raw).decode("ascii").rstrip("=")
    groups = [b32[i:i + 4] for i in range(0, len(b32), 4)]
    return "-".join(groups)


def hash_recovery_key(rk: str) -> str:
    return hashlib.sha256(rk.encode("ascii")).hexdigest()


def verify_recovery_key(rk: str, stored_hash: str) -> bool:
    # 同 verify_proxy_token 一樣用 constant-time 比較，避免時序側信道（F2）
    try:
        return hmac.compare_digest(hash_recovery_key(rk), stored_hash)
    except Exception:
        return False


# ---------------- Proxy Token（micro-contract #1）----------------
# 32-byte CSPRNG、hex 編碼、持久化只存 SHA-256 hash、constant-time 比較。
# plaintext token 只可以存在：①初次生成回應 ②瞬態 request memory ③reveal/copy UI state。
def gen_proxy_token() -> tuple[str, str]:
    """回傳 (plaintext_hex, sha256_hash_hex)。plaintext 只顯一次。"""
    raw = secrets.token_bytes(32)          # 絕對 CSPRNG，唔可以 user-defined
    plaintext = raw.hex()                  # transport / display 編碼 = hex
    return plaintext, hashlib.sha256(raw).hexdigest()


def hash_proxy_token(plaintext_hex: str) -> str:
    return hashlib.sha256(bytes.fromhex(plaintext_hex)).hexdigest()


def verify_proxy_token(plaintext_hex: str, stored_hash: str) -> bool:
    try:
        return hmac.compare_digest(hash_proxy_token(plaintext_hex), stored_hash)
    except Exception:
        return False

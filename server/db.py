"""KeyRelay 鑰驛 — SQLite 資料層 + 保管庫高階操作。

所有 credential 嘅 secret 都用 DEK(AES-256-GCM) 加密後先落碟；
DEK 本身用 KEK 包住落碟，KEK 可選擇存放於 macOS Keychain（auto-unseal）；DEK 只存在解鎖後嘅記憶體。
"""
import json
import sqlite3
import hmac
import subprocess
import datetime as dt
from typing import Optional
from argon2 import low_level
from argon2.low_level import Type

from . import config, crypto


# ---------- macOS Keychain KEK（auto-unseal） ----------
_KEYCHAIN_SVC = "com.keyrelay.kek"
_KEYCHAIN_ACCT = "vault-auto-unseal"
# DEK 直存（多用戶 migrate 後 auto-unseal 用；獨立 service 名，唔影響舊 KEK 條目）
_KEYCHAIN_SVC_DEK = "com.keyrelay.dek"
_KEYCHAIN_ACCT_DEK = "vault-auto-unseal-dek"


def _kek_b64(kek: bytes) -> str:
    """KEK → base64（方便存 Keychain 字串值）。"""
    import base64
    return base64.b64encode(kek).decode("ascii")


def _b64_kek(s: str) -> bytes:
    """base64 → KEK。"""
    import base64
    return base64.b64decode(s.encode("ascii"))


def save_kek_to_keychain(kek: bytes) -> bool:
    """將 KEK 存入 macOS Keychain。成功 True / 失敗 False（跨平台兼容）。

    ⚠️ 唔好假設讀取會彈 TouchID／密碼 prompt：實測（2026-09-07）headless server
    直接 `security find-generic-password -w` 就讀到，冇任何 prompt。
    Keychain 提供嘅係「磁碟加密 + 用戶已登入 session」級別保護，**唔係 per-read
    生物驗證**。要真·生物驗證要另做（#3i：WebAuthn PRF / SecAccessControl），
    用戶 2026-09-07 拍板暫緩（單人機、無其他 user、restart 已免密碼）。
    """
    try:
        b64 = _kek_b64(kek)
        subprocess.run(
            ["security", "add-generic-password",
             "-s", _KEYCHAIN_SVC, "-a", _KEYCHAIN_ACCT,
             "-w", b64,
             "-U"],  # 更新已有條目
            check=True, capture_output=True, timeout=10,
        )
        return True
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return False  # 非 macOS 或 security 指令失敗 → 靜默降級


def load_kek_from_keychain() -> Optional[bytes]:
    """從 macOS Keychain 讀取 KEK。成功返 bytes / 失敗返 None。"""
    try:
        r = subprocess.run(
            ["security", "find-generic-password",
             "-s", _KEYCHAIN_SVC, "-a", _KEYCHAIN_ACCT, "-w"],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return _b64_kek(r.stdout.strip())
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None


def remove_kek_from_keychain() -> bool:
    """刪除 Keychain 中嘅 KEK（lock 時呼叫）。"""
    try:
        subprocess.run(
            ["security", "delete-generic-password",
             "-s", _KEYCHAIN_SVC, "-a", _KEYCHAIN_ACCT],
            check=True, capture_output=True, timeout=10,
        )
        return True
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return False


def seal_canary(dek: bytes) -> None:
    """用 DEK 加密一條 canary 落 vault_meta，畀開機時驗 DEK 真偽（#3h）。

    點解要 canary：Keychain 入面可能殘留**錯嘅** DEK（例如跑測試寫入嘅測試 DEK），
    單靠「讀到 DEK」唔足以證明佢解到呢個 vault；要有一個只有正確 DEK 先解得開嘅值。
    canary 係密文，冇 DEK 就係廢 bytes，放 vault_meta 唔會洩漏。
    """
    ct = crypto.aead_encrypt(b"keyrelay-dek-canary-v1", dek)
    meta_set("dek_canary", json.dumps(ct))


def verify_dek(dek: bytes) -> bool:
    """驗 DEK 係咪屬於呢個 vault。解唔開即 raise（caller 當 locked 處理）。

    優先用 vault_meta 嘅 canary；舊 vault 冇 canary 就退而求其次解第一條 credential；
    連 credential 都冇（全新 vault）→ 無從反證，當通過。
    """
    canary = meta_get("dek_canary")
    if canary:
        crypto.aead_decrypt(json.loads(canary), dek)
        return True
    with _conn() as c:
        row = c.execute(
            "SELECT enc_secret, secret_nonce FROM credentials LIMIT 1").fetchone()
    if row:
        crypto.aead_decrypt({"nonce": row["secret_nonce"], "ct": row["enc_secret"]}, dek)
    return True


def auto_unlock() -> Optional[bytes]:
    """嘗試從 Keychain 自動解鎖，返 DEK bytes / 失敗返 None。

    兩條路徑（優先序）：
      A) DEK 直存（_KEYCHAIN_SVC_DEK）——多用戶 migrate 後嘅正確做法。
         login 時已知 DEK 明文，直接交畀 macOS Keychain 保護（Keychain 本身已加密）。
         注意：實測讀取**唔會**彈 TouchID prompt（見 save_kek_to_keychain 註解）。
      B) 舊 KEK 派生（向下相容單密碼 vault）——用 KEK 解 meta.enc_dek。

    點解要 A：多用戶架構（Phase 2D-1）下 DEK 係按用戶加密存放，
    而 login 存嘅 KEK 係「主密碼 + vault salt」派生嘅 vault 級 KEK，
    兩者對唔上 → B 永遠解唔開（InvalidTag）。A 直接存 DEK，100% 可用。
    """
    # A) DEK 直存
    dek_b = load_dek_from_keychain()
    if dek_b is not None:
        return dek_b
    # B) 舊 KEK 派生（向下相容）
    kek_b = load_kek_from_keychain()
    if kek_b is None:
        return None
    try:
        enc_dek = {"nonce": meta_get("dek_nonce"), "ct": meta_get("enc_dek")}
        return crypto.aead_decrypt(enc_dek, kek_b)
    except Exception:
        return None  # KEK 唔啱（可能 user 改過密碼但未更新 Keychain）


# ---------- DEK 直存（多用戶 migrate 後 auto-unseal 的正確做法）----------
def save_dek_to_keychain(dek: bytes) -> bool:
    """將 DEK 明文交畀 macOS Keychain 保護（auto-unseal 用）。成功 True / 失敗 False。"""
    try:
        b64 = _kek_b64(dek)   # 只係 base64 編碼，函數名沿用
        subprocess.run(
            ["security", "add-generic-password",
             "-s", _KEYCHAIN_SVC_DEK, "-a", _KEYCHAIN_ACCT_DEK,
             "-w", b64, "-U"],
            check=True, capture_output=True, timeout=10,
        )
        return True
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return False  # 非 macOS 或 security 指令失敗 → 靜默降級


def load_dek_from_keychain() -> Optional[bytes]:
    """從 macOS Keychain 讀取 DEK。成功返 bytes / 失敗返 None。"""
    try:
        r = subprocess.run(
            ["security", "find-generic-password",
             "-s", _KEYCHAIN_SVC_DEK, "-a", _KEYCHAIN_ACCT_DEK, "-w"],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return _b64_kek(r.stdout.strip())
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None


def remove_dek_from_keychain() -> bool:
    """刪除 Keychain 中嘅 DEK（lock 時呼叫，強制下次手動解鎖）。"""
    try:
        subprocess.run(
            ["security", "delete-generic-password",
             "-s", _KEYCHAIN_SVC_DEK, "-a", _KEYCHAIN_ACCT_DEK],
            check=True, capture_output=True, timeout=10,
        )
        return True
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return False


def _conn():
    c = sqlite3.connect(config.DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _conn() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS vault_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '未分類',
                tags TEXT NOT NULL DEFAULT '[]',
                key_hint TEXT NOT NULL DEFAULT '',
                enc_secret TEXT NOT NULL,
                secret_nonce TEXT NOT NULL,
                expiry TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'openai',
                models TEXT NOT NULL DEFAULT '[]',
                owner_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        # 1b 擴展欄位（idempotent）
        _add_col(c, "credentials", "provider", "TEXT NOT NULL DEFAULT 'openai'")
        _add_col(c, "credentials", "models", "TEXT NOT NULL DEFAULT '[]'")
        _add_col(c, "credentials", "owner_id", "INTEGER")
        # Phase 2：路由策略用（failover priority / weighted weight），持久化避免 unlock 重置
        _add_col(c, "credentials", "priority", "INTEGER NOT NULL DEFAULT 0")
        _add_col(c, "credentials", "weight", "INTEGER NOT NULL DEFAULT 1")
        # Phase 2.5-ext：endpoint discovery + per-cred pricing override
        #   endpoint_base_url：覆蓋預設上游 URL（custom 走呢條；openai/anthropic 留空 = 用 config 預設）
        #   endpoint_kind    ：discover 結果（openai / anthropic / google / custom），空 = 未驗證
        #   provider_label   ：UI friendly name（e.g. "NVIDIA NIM"、"OpenAI"）
        #   discovered_models：discover 返嘅 model id list（JSON），唔等於 user-selected models
        #   discovered_at    ：上次成功 discover 嘅 ISO timestamp
        #   pricing_json     ：per-cred pricing override {"model_id":{"input":0.005,"output":0.015}}；
        #                     engine 計 cost 時 merge 落 MODEL_CAPABILITIES（miss fallback）
        #   Phase 3.2：pricing JSON 加密儲存
        #   enc_pricing_json：AES-256-GCM 加密後嘅 ciphertext（同 enc_secret 格式）
        #   pricing_json_nonce：GCM nonce（同 secret_nonce 格式）
        _add_col(c, "credentials", "endpoint_base_url", "TEXT NOT NULL DEFAULT ''")
        _add_col(c, "credentials", "endpoint_kind", "TEXT NOT NULL DEFAULT ''")
        _add_col(c, "credentials", "provider_label", "TEXT NOT NULL DEFAULT ''")
        _add_col(c, "credentials", "discovered_models", "TEXT NOT NULL DEFAULT '[]'")
        _add_col(c, "credentials", "discovered_at", "TEXT NOT NULL DEFAULT ''")
        _add_col(c, "credentials", "pricing_json", "TEXT NOT NULL DEFAULT '{}'")
        _add_col(c, "credentials", "enc_pricing_json", "TEXT NOT NULL DEFAULT ''")
        _add_col(c, "credentials", "pricing_json_nonce", "TEXT NOT NULL DEFAULT ''")
        # Phase 2D-1：多 user
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                pw_hash TEXT NOT NULL,
                kek_salt TEXT NOT NULL,
                enc_dek TEXT NOT NULL,
                dek_nonce TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                created_at TEXT NOT NULL
            )"""
        )
        # Phase 2D-2：token revocation — jti 黑名單（廢單一 token / 自己 logout）
        c.execute(
            """CREATE TABLE IF NOT EXISTS revoked_jti (
                jti TEXT PRIMARY KEY,
                exp INTEGER,
                revoked_at TEXT
            )"""
        )
        # Phase 3：events 時間線（bounded ring buffer，metadata only）
        c.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                event TEXT NOT NULL,
                key_id INTEGER,
                provider TEXT,
                model TEXT,
                status INTEGER,
                category TEXT,
                agent_id INTEGER,
                raw TEXT
            )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
        # Phase 1：Agent Management（PRD §3 1.8 IDE 連接狀態）— 手動新增 + 狀態監控；自動掃描留 Phase 2
        c.execute(
            """CREATE TABLE IF NOT EXISTS agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'custom',
                api_base_url TEXT NOT NULL DEFAULT '',
                config_path TEXT NOT NULL DEFAULT '',
                credential_id INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                last_seen TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        # Phase 2 後段：per-agent token（只存 hash；plaintext 只顯一次）
        _add_col(c, "agents", "token_hash", "TEXT")
        # Phase 2.5：自動掃描發現嘅 model 清單（JSON array）
        _add_col(c, "agents", "discovered_models", "TEXT")
        # Phase 2E：Service Token（M2M 長期憑證）——非人類、可撤銷、豁免 15 分鐘閒置自鎖。
        # 只存 sha256 hash；plaintext 只顯一次；權限用 scopes(JSON array) 做最小授權。
        c.execute(
            """CREATE TABLE IF NOT EXISTS service_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                integration TEXT NOT NULL DEFAULT 'custom',
                token_hash TEXT NOT NULL,
                prefix TEXT NOT NULL DEFAULT '',
                scopes TEXT NOT NULL DEFAULT '[]',
                active INTEGER NOT NULL DEFAULT 1,
                expiry TEXT NOT NULL DEFAULT '',
                last_used TEXT,
                use_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_service_tokens_hash ON service_tokens(token_hash)"
        )
        # Phase 2E：Webhook（webhook:send / webhook:receive 範圍落地）
        # - webhook_subscribers：admin 註冊嘅派送目標（URL + 事件 + HMAC secret）
        # - webhook_events：入站 / 出站 webhook 審計 log（只記 metadata，唔記 secret）
        c.execute(
            """CREATE TABLE IF NOT EXISTS webhook_subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                events TEXT NOT NULL DEFAULT '[]',
                secret TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                failure_count INTEGER NOT NULL DEFAULT 0,
                last_delivered TEXT,
                last_status INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS webhook_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                event TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                delivered_at TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_webhook_events_created ON webhook_events(created_at)"
        )
        # Phase 3.2：metrics snapshots（persisted aggregated metrics，每小時 + 每日）
        c.execute(
            """CREATE TABLE IF NOT EXISTS metrics_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bucket TEXT NOT NULL DEFAULT 'hourly',
                ts TEXT NOT NULL,
                total_requests INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                tokens_total INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                latency_avg_ms REAL NOT NULL DEFAULT 0.0,
                latency_p50 REAL NOT NULL DEFAULT 0.0,
                latency_p95 REAL NOT NULL DEFAULT 0.0,
                by_key_json TEXT NOT NULL DEFAULT '[]',
                by_provider_json TEXT NOT NULL DEFAULT '[]'
            )"""
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_metrics_snapshots_bucket_ts "
            "ON metrics_snapshots(bucket, ts)"
        )
        # Phase 2F：per-key per-model 餘額追蹤（rate limit / quota）
        #   從 upstream response headers 抽取 x-ratelimit-* 資訊，定期刷新
        #   key_id + model 唯一約束：同一 key 同一 model 只存一條最新記錄
        c.execute(
            """CREATE TABLE IF NOT EXISTS key_balances (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_id INTEGER NOT NULL,
                model TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT '',
                rpm_remaining INTEGER NOT NULL DEFAULT -1,
                rpm_limit INTEGER NOT NULL DEFAULT -1,
                tpm_remaining INTEGER NOT NULL DEFAULT -1,
                tpm_limit INTEGER NOT NULL DEFAULT -1,
                reset_at TEXT NOT NULL DEFAULT '',
                balance_pct REAL NOT NULL DEFAULT 100.0,
                tier TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                UNIQUE(key_id, model)
            )"""
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_key_balances_key_id ON key_balances(key_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_key_balances_provider ON key_balances(provider)"
        )

def _add_col(c, table, col, definition):
    cols = [r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()]
    if col not in cols:
        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")


# ---------- meta ----------
def meta_get(key: str):
    with _conn() as c:
        row = c.execute("SELECT value FROM vault_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def meta_set(key: str, value: str):
    with _conn() as c:
        c.execute(
            "INSERT INTO vault_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ---------- token revocation（Phase 2D-2）----------
def revoke_jti(jti: str, exp: int = None):
    """將一個 jti 加入黑名單（廢單一 token / 自己 logout）。"""
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO revoked_jti(jti, exp, revoked_at) VALUES(?, ?, ?)",
            (jti, exp, dt.datetime.now(dt.timezone.utc).isoformat()),
        )


def load_revoked_jtis() -> set:
    """開機時撈返黑名單入記憶體。"""
    with _conn() as c:
        return {r["jti"] for r in c.execute("SELECT jti FROM revoked_jti").fetchall()}


def set_revoked_epoch(scope: str, uid: int = None):
    """scope='all' → 全員登出；scope='user' → 該 uid 所有 iat < epoch 嘅 token 失效。

    epoch 取 now+1（秒）：整秒粒度下 token 同 revoke 可能同秒，令 iat==epoch。
    設 +1 確保同秒舊 token（iat==now）會被 < 判到；revoke 後新登入（iat>=now+1）
    唔會被誤殺（只係 revoke 當秒內 re-login 有 ~1s lockout 窗口，可接受）。
    """
    key = "revoked_all_at" if scope == "all" else f"revoked_user_{uid}_at"
    meta_set(key, str(int(dt.datetime.now(dt.timezone.utc).timestamp()) + 1))


def get_revoked_epoch(scope: str, uid: int = None) -> Optional[int]:
    key = "revoked_all_at" if scope == "all" else f"revoked_user_{uid}_at"
    v = meta_get(key)
    return int(v) if v else None


def is_setup() -> bool:
    return meta_get("setup_done") == "1"


# ---------- proxy token hash（只存 hash，唔存 plaintext；micro-contract #1）----------
def get_proxy_token_hash():
    return meta_get("proxy_token_hash")


def set_proxy_token_hash(h: str):
    meta_set("proxy_token_hash", h)


# ---------- 建立保管庫 ----------
def create_vault(password: str) -> str:
    """首次建立：產生 salt / DEK / KEK，包好 DEK 同 recovery DEK，回傳 recovery key（只顯示一次）。"""
    if is_setup():
        raise RuntimeError("vault 已存在")

    salt = crypto.gen_salt()
    dek = crypto.gen_dek()

    kek = crypto.derive_kek(password.encode("utf-8"), salt)
    enc_dek = crypto.aead_encrypt(dek, kek)

    recovery_key = crypto.gen_recovery_key()
    recovery_kek = crypto.derive_kek(recovery_key.encode("ascii"), salt)
    enc_dek_recovery = crypto.aead_encrypt(dek, recovery_kek)
    recovery_hash = crypto.hash_recovery_key(recovery_key)

    meta_set("salt", crypto._b64(salt))
    meta_set("enc_dek", enc_dek["ct"])
    meta_set("dek_nonce", enc_dek["nonce"])
    meta_set("enc_dek_recovery", enc_dek_recovery["ct"])
    meta_set("recovery_nonce", enc_dek_recovery["nonce"])
    meta_set("recovery_hash", recovery_hash)
    meta_set("setup_done", "1")
    return recovery_key


# ---------- 解鎖 ----------
def unlock(password: str):
    """驗證主密碼，成功回傳 DEK（記憶體用）並同步 KEK 至 Keychain（auto-unseal），失敗回傳 None。"""
    salt_b = crypto._unb64(meta_get("salt"))
    enc_dek = {"nonce": meta_get("dek_nonce"), "ct": meta_get("enc_dek")}
    kek = crypto.derive_kek(password.encode("utf-8"), salt_b)
    try:
        dek = crypto.aead_decrypt(enc_dek, kek)
        save_kek_to_keychain(kek)  # auto-unseal：下次重啟免密碼
        return dek
    except Exception:
        return None


def reset_with_recovery(recovery_key: str, new_password: str) -> str:
    """用 recovery key 重置主密碼；成功後舊 recovery key 失效，回傳新 recovery key（只顯示一次）。"""
    stored_hash = meta_get("recovery_hash")
    if not crypto.verify_recovery_key(recovery_key, stored_hash):
        raise PermissionError("recovery key 唔啱")

    salt_b = crypto._unb64(meta_get("salt"))
    enc_dek_rec = {"nonce": meta_get("recovery_nonce"), "ct": meta_get("enc_dek_recovery")}
    recovery_kek = crypto.derive_kek(recovery_key.encode("ascii"), salt_b)
    dek = crypto.aead_decrypt(enc_dek_rec, recovery_kek)

    # 用新密碼重包 DEK
    new_kek = crypto.derive_kek(new_password.encode("utf-8"), salt_b)
    enc_dek = crypto.aead_encrypt(dek, new_kek)
    meta_set("enc_dek", enc_dek["ct"])
    meta_set("dek_nonce", enc_dek["nonce"])

    # 強制生成新 recovery key（舊嘅即刻失效）
    new_rk = crypto.gen_recovery_key()
    new_rk_kek = crypto.derive_kek(new_rk.encode("ascii"), salt_b)
    enc_dek_recovery = crypto.aead_encrypt(dek, new_rk_kek)
    meta_set("enc_dek_recovery", enc_dek_recovery["ct"])
    meta_set("recovery_nonce", enc_dek_recovery["nonce"])
    meta_set("recovery_hash", crypto.hash_recovery_key(new_rk))
    return new_rk


# ---------- 多 user（Phase 2D-1）----------
def count_users() -> int:
    with _conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()
    return row["n"] if row else 0


def get_user_by_username(username: str):
    with _conn() as c:
        return c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()


def verify_user_password(username: str, password: str) -> bool:
    u = get_user_by_username(username)
    if not u:
        return False
    try:
        return low_level.verify_secret(u["pw_hash"], password.encode("utf-8"), type=Type.ID)
    except Exception:
        return False


def _argon_hash(password: str, salt: bytes) -> str:
    return low_level.hash_secret(
        password.encode("utf-8"), salt,
        time_cost=config.ARGON_TIME_COST,
        memory_cost=config.ARGON_MEM_COST,
        parallelism=config.ARGON_PARALLELISM,
        hash_len=config.ARGON_HASH_LEN,
        type=Type.ID,
        version=low_level.ARGON2_VERSION,
    )


def create_user(username: str, password: str, dek: bytes, role: str = "viewer") -> int:
    """建立 user 並將 vault DEK 用該 user 嘅 KEK 包好落碟（per-user envelope）。"""
    if get_user_by_username(username):
        raise RuntimeError("username 已存在")
    kek_salt = crypto.gen_salt()
    kek = crypto.derive_kek(password.encode("utf-8"), kek_salt)
    enc = crypto.aead_encrypt(dek, kek)
    pw_hash = _argon_hash(password, kek_salt)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO users(username, pw_hash, kek_salt, enc_dek, dek_nonce, role, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (username, pw_hash, crypto._b64(kek_salt), enc["ct"], enc["nonce"], role, now),
        )
        return cur.lastrowid


def user_dek(username: str, password: str):
    """驗證密碼並解密出 vault DEK（None = 失敗）。"""
    u = get_user_by_username(username)
    if not u:
        return None
    try:
        if not low_level.verify_secret(u["pw_hash"], password.encode("utf-8"), type=Type.ID):
            return None
    except Exception:
        return None
    kek = crypto.derive_kek(password.encode("utf-8"), crypto._unb64(u["kek_salt"]))
    try:
        return crypto.aead_decrypt({"nonce": u["dek_nonce"], "ct": u["enc_dek"]}, kek)
    except Exception:
        return None


def list_users():
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, username, role, created_at FROM users ORDER BY id").fetchall()]


# ---------- Phase 3 擴展：trends + export ----------
def get_trends(window: str = "24h"):
    """回傳 trends：聚合 count（series）+ 時間分桶（chart，畀線圖用）。

    回傳 dict：
      - window: 原樣
      - series: [{provider, model, status, cnt, ts}, ...]（舊格式，向前兼容）
      - chart:  [{provider, points:[{t, count}, ...]}, ...]（每 provider 一條時間線）
    """
    import time
    from collections import defaultdict
    now = time.time()
    if window == "7d":
        since = now - 7 * 86400
        bucket = 6 * 3600
    elif window == "30d":
        since = now - 30 * 86400
        bucket = 86400
    else:
        since = now - 86400  # 24h
        bucket = 3600
    nbuckets = int((now - since) // bucket) + 1
    with _conn() as c:
        rows = c.execute("""
            SELECT provider, model, status, COUNT(*) as cnt, ts
            FROM events
            WHERE ts >= ? AND provider IS NOT NULL
            GROUP BY provider, model, status
            ORDER BY ts ASC
        """, (since,)).fetchall()
        series = [dict(r) for r in rows]
        raw = c.execute(
            "SELECT provider, ts FROM events WHERE ts >= ? AND provider IS NOT NULL",
            (since,),
        ).fetchall()
    # 時間分桶：每 provider 一條線
    prov_buckets = defaultdict(lambda: [0] * nbuckets)
    for r in raw:
        idx = int((r["ts"] - since) // bucket)
        if 0 <= idx < nbuckets:
            prov_buckets[r["provider"]][idx] += 1
    chart = []
    for prov, counts in prov_buckets.items():
        chart.append({
            "provider": prov,
            "points": [{"t": since + i * bucket, "count": counts[i]} for i in range(nbuckets)],
        })
    return {"window": window, "series": series, "chart": chart}


def export_events(limit: int = 500) -> str:
    """CSV 匯出 events（metadata only）。"""
    import io, csv
    rows = list_events(limit=limit)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["id", "ts", "event", "key_id", "provider", "model", "status", "category", "agent_id"])
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k, "") for k in ["id", "ts", "event", "key_id", "provider", "model", "status", "category", "agent_id"]})
    return buf.getvalue()



def write_snapshot(bucket: str, ts_iso: str, snap: dict) -> int:
    """Persist one metrics snapshot row. Returns rowid."""
    by_key_raw = snap.get("by_key", {})
    by_key_list = [{"key": k, **v} for k, v in by_key_raw.items()]
    by_prov_raw = snap.get("by_provider", {})
    by_prov_list = [{"provider": k, **v} for k, v in by_prov_raw.items()]
    with _conn() as c:
        c.execute(
            """INSERT INTO metrics_snapshots
               (bucket, ts, total_requests, success_count, failure_count,
                tokens_total, cost_usd, latency_avg_ms, latency_p50, latency_p95,
                by_key_json, by_provider_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                bucket, ts_iso,
                snap.get("total_requests", 0),
                snap.get("success_count", 0),
                snap.get("failure_count", 0),
                snap.get("tokens", {}).get("total", 0),
                snap.get("cost_usd", 0.0),
                snap.get("latency_ms", {}).get("avg", 0.0),
                snap.get("latency_ms", {}).get("p50", 0.0),
                snap.get("latency_ms", {}).get("p95", 0.0),
                __import__("json").dumps(by_key_list, ensure_ascii=False),
                __import__("json").dumps(by_prov_list, ensure_ascii=False),
            ),
        )
        return c.execute("SELECT last_insert_rowid()").fetchone()[0]


def prune_snapshots(max_hourly_days: int = 7, max_daily_days: int = 90) -> int:
    """Delete expired hourly/daily rows. Returns deleted count."""
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    cutoff_h = (now - _dt.timedelta(days=max_hourly_days)).isoformat()
    cutoff_d = (now - _dt.timedelta(days=max_daily_days)).isoformat()
    with _conn() as c:
        h = c.execute("DELETE FROM metrics_snapshots WHERE bucket='hourly' AND ts <?", (cutoff_h,)).rowcount
        d = c.execute("DELETE FROM metrics_snapshots WHERE bucket='daily' AND ts <?", (cutoff_d,)).rowcount
        return h + d


def get_metrics_history(window: str = "7d", granularity: str = "daily", owner_ids: list = None):
    """Return historical metrics rows from metrics_snapshots.

    Args:
        window: "24h" | "7d" | "30d"
        granularity: "hourly" or "daily"

    Returns dict:
        window, granularity, since_iso, data: [ {ts, total_requests, success_count, failure_count,
                                                 tokens_total, cost_usd, latency_avg_ms,
                                                 latency_p50, latency_p95, by_key, by_provider}, ... ]
    """
    import time as _time, datetime as _dt
    now_ts = _time.time()
    if window == "24h":
        since_ts = now_ts - 86400
    elif window == "30d":
        since_ts = now_ts - 30 * 86400
    else:
        since_ts = now_ts - 7 * 86400
    since_iso = _dt.datetime.fromtimestamp(since_ts, tz=_dt.timezone.utc).isoformat()
    with _conn() as c:
        rows = c.execute(
            """SELECT bucket, ts, total_requests, success_count, failure_count,
                      tokens_total, cost_usd, latency_avg_ms, latency_p50, latency_p95,
                      by_key_json, by_provider_json
               FROM metrics_snapshots
               WHERE ts >= ? AND bucket = ?
               ORDER BY ts ASC""",
            (since_iso, granularity),
        ).fetchall()
    owned_str = {str(i) for i in owner_ids} if owner_ids else None
    data = []
    for r in rows:
        by_key = __import__("json").loads(r["by_key_json"])        # list of {"key":..., ...}
        by_provider = __import__("json").loads(r["by_provider_json"])  # list of {"provider":..., ...}
        if owned_str is not None:
            # #3d viewer owner-scoping：只留 owned key，重計聚合（by_key/by_provider 係 list 格式）
            scoped = [item for item in by_key if item.get("key") in owned_str]
            total_requests = sum(item.get("requests", 0) for item in scoped)
            success_count = sum(item.get("success", 0) for item in scoped)
            failure_count = sum(item.get("failures", 0) for item in scoped)
            tokens_total = sum(item.get("total_tokens", 0) for item in scoped)
            cost_usd = round(sum(item.get("cost_usd", 0) for item in scoped), 6)
            bp: dict = {}
            for item in scoped:
                prov = item.get("provider", "")
                if not prov:
                    continue
                b = bp.setdefault(prov, {"requests": 0, "success": 0, "failures": 0,
                                         "total_tokens": 0, "cost_usd": 0.0})
                b["requests"] += item.get("requests", 0)
                b["success"] += item.get("success", 0)
                b["failures"] += item.get("failures", 0)
                b["total_tokens"] += item.get("total_tokens", 0)
                b["cost_usd"] += item.get("cost_usd", 0)
            by_provider = [{"provider": p, **b, "cost_usd": round(b["cost_usd"], 6)} for p, b in bp.items()]
        else:
            scoped = by_key
            total_requests = r["total_requests"]
            success_count = r["success_count"]
            failure_count = r["failure_count"]
            tokens_total = r["tokens_total"]
            cost_usd = round(r["cost_usd"], 6)
        data.append({
            "bucket": r["bucket"],
            "ts": r["ts"],
            "total_requests": total_requests,
            "success_count": success_count,
            "failure_count": failure_count,
            "tokens_total": tokens_total,
            "cost_usd": cost_usd,
            "latency_avg_ms": round(r["latency_avg_ms"], 2),
            "latency_p50": round(r["latency_p50"], 2),
            "latency_p95": round(r["latency_p95"], 2),
            "by_key": scoped,
            "by_provider": by_provider,
        })
    return {"window": window, "granularity": granularity, "since_iso": since_iso, "data": data}



def export_metrics() -> str:
    """CSV 匯出目前 metrics（snapshot）。"""
    import io, csv
    try:
        from server.proxy import metrics as _m
        snap = _m.metrics.snapshot()
    except Exception:
        snap = {}
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["key", "value"])
    writer.writeheader()
    for k, v in snap.items():
        writer.writerow({"key": k, "value": v})
    return buf.getvalue()


# ---------- Phase 2F：per-key per-model 餘額追蹤 ----------
def upsert_balance(key_id: int, model: str, provider: str = "",
                   rpm_remaining: int = -1, rpm_limit: int = -1,
                   tpm_remaining: int = -1, tpm_limit: int = -1,
                   reset_at: str = "", balance_pct: float = 100.0,
                   tier: str = "") -> int:
    """Upsert 一條 key_balances 記錄（UNIQUE(key_id, model)）。
    返回 row id。"""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            """INSERT INTO key_balances (key_id, model, provider, rpm_remaining, rpm_limit,
                tpm_remaining, tpm_limit, reset_at, balance_pct, tier, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(key_id, model) DO UPDATE SET
                provider=excluded.provider,
                rpm_remaining=excluded.rpm_remaining, rpm_limit=excluded.rpm_limit,
                tpm_remaining=excluded.tpm_remaining, tpm_limit=excluded.tpm_limit,
                reset_at=excluded.reset_at, balance_pct=excluded.balance_pct,
                tier=excluded.tier, updated_at=excluded.updated_at""",
            (key_id, model, provider, rpm_remaining, rpm_limit,
             tpm_remaining, tpm_limit, reset_at, balance_pct, tier, now),
        )
        return c.execute("SELECT last_insert_rowid()").fetchone()[0]


def get_balances(provider_filter: str = "", tier_filter: str = "",
                 page: int = 1, per_page: int = 10, owner_ids: list = None) -> dict:
    """查詢餘額列表，支援 provider/tier 篩選 + 分頁 + owner 過濾（viewer 用）。
    Returns dict: total, page, per_page, data: [ {key_id, model, provider, ...}, ... ]
    """
    if owner_ids is not None and len(owner_ids) == 0:
        return {"total": 0, "page": page, "per_page": per_page, "data": []}
    where_parts = []
    params = []
    if provider_filter:
        where_parts.append("provider=?")
        params.append(provider_filter)
    if tier_filter:
        where_parts.append("tier=?")
        params.append(tier_filter)
    if owner_ids:
        ph = ",".join("?" * len(owner_ids))
        where_parts.append(f"key_id IN ({ph})")
        params.extend(owner_ids)
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    with _conn() as c:
        total = c.execute(f"SELECT COUNT(*) FROM key_balances{where_sql}", params).fetchone()[0]
        offset = (page - 1) * per_page
        rows = c.execute(
            f"""SELECT kb.*, c.name AS cred_name, c.key_hint, c.category
                FROM key_balances kb
                LEFT JOIN credentials c ON c.id = kb.key_id
                {where_sql}
                ORDER BY kb.key_id, kb.model
                LIMIT ? OFFSET?""",
            (*params, per_page, offset),
        ).fetchall()
    data = []
    for r in rows:
        data.append({
            "id": r["id"], "key_id": r["key_id"],
            "cred_name": r["cred_name"] or f"key#{r['key_id']}",
            "key_hint": r["key_hint"] or "",
            "model": r["model"], "provider": r["provider"],
            "rpm_remaining": r["rpm_remaining"], "rpm_limit": r["rpm_limit"],
            "tpm_remaining": r["tpm_remaining"], "tpm_limit": r["tpm_limit"],
            "reset_at": r["reset_at"], "balance_pct": round(r["balance_pct"], 1),
            "tier": r["tier"], "updated_at": r["updated_at"],
            "category": r["category"] or "",
        })
    return {"total": total, "page": page, "per_page": per_page, "data": data}


def get_balances_by_key(key_id: int) -> list:
    """取某個 credential 嘅全部模型餘額（用於帳戶卡片展示）。"""
    with _conn() as c:
        rows = c.execute(
            """SELECT * FROM key_balances WHERE key_id=?
               ORDER BY model""", (key_id,),
        ).fetchall()
    return [{
        "id": r["id"], "model": r["model"], "provider": r["provider"],
        "rpm_remaining": r["rpm_remaining"], "rpm_limit": r["rpm_limit"],
        "tpm_remaining": r["tpm_remaining"], "tpm_limit": r["tpm_limit"],
        "reset_at": r["reset_at"], "balance_pct": round(r["balance_pct"], 1),
        "tier": r["tier"], "updated_at": r["updated_at"],
    } for r in rows]


def delete_balance(key_id: int, model: str) -> bool:
    """刪除一條餘額記錄。"""
    with _conn() as c:
        cur = c.execute("DELETE FROM key_balances WHERE key_id=? AND model=?", (key_id, model))
        return cur.rowcount > 0


# ---------- Phase 3：events 時間線（bounded ring buffer，metadata only）----------
def append_event(ts: float, event: str, key_id=None, provider=None, model=None,
                 status=None, category=None, agent_id=None, raw=None):
    """Insert one event row and enforce the 1000-row ring buffer."""
    # dynamic columns/values for optional fields
    cols = ["ts", "event"]
    vals = [ts, event]
    if key_id is not None:
        cols.append("key_id"); vals.append(key_id)
    if provider is not None:
        cols.append("provider"); vals.append(provider)
    if model is not None:
        cols.append("model"); vals.append(model)
    if status is not None:
        cols.append("status"); vals.append(status)
    if category is not None:
        cols.append("category"); vals.append(category)
    if agent_id is not None:
        cols.append("agent_id"); vals.append(agent_id)
    if raw is not None:
        cols.append("raw"); vals.append(str(raw))
    with _conn() as c:
        c.execute(
            f"INSERT INTO events ({', '.join(cols)}) VALUES ({','.join(['?'] * len(vals))})",
            vals,
        )
        c.execute("DELETE FROM events WHERE id NOT IN ("
                  "SELECT id FROM events ORDER BY ts DESC, id DESC LIMIT 1000)")
    # Direct insert from _log() fields: _log() 完 Record 後直接 call 本函數，
    # capture 留其他測試用（唔 flush），因此 skip flush。
    # flush_activitylog_capture() 是 bulk insert 捕獲佮已 capture 清單嘅方法，唔自動 flush。


def list_events(limit: int = 50, offset: int = 0,
                event_type=None, key_id=None, provider=None):
    with _conn() as c:
        cond = []
        args = []
        if event_type:
            cond.append("event=?")
            args.append(event_type)
        if key_id is not None:
            cond.append("key_id=?")
            args.append(int(key_id))
        if provider:
            cond.append("provider=?")
            args.append(provider)
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        rows = c.execute(
            f"SELECT id, ts, event, key_id, provider, model, status, category, agent_id, raw"
            f" FROM events{where} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            (*args, int(limit), int(offset))).fetchall()
        return [dict(r) for r in rows]


def delete_user(uid: int):
    with _conn() as c:
        c.execute("DELETE FROM users WHERE id=?", (uid,))


def bootstrap_vault(username: str, password: str, role: str = "admin") -> tuple[str, str]:
    """首次建立：產生 salt / DEK，建 admin user（DEK 用 admin KEK 包），回傳 (recovery_key, jwt_secret)。"""
    if is_setup():
        raise RuntimeError("vault 已存在")
    salt = crypto.gen_salt()
    dek = crypto.gen_dek()
    kek = crypto.derive_kek(password.encode("utf-8"), salt)
    enc_dek = crypto.aead_encrypt(dek, kek)
    recovery_key = crypto.gen_recovery_key()
    recovery_kek = crypto.derive_kek(recovery_key.encode("ascii"), salt)
    enc_dek_recovery = crypto.aead_encrypt(dek, recovery_kek)
    recovery_hash = crypto.hash_recovery_key(recovery_key)
    meta_set("salt", crypto._b64(salt))
    meta_set("enc_dek", enc_dek["ct"])
    meta_set("dek_nonce", enc_dek["nonce"])
    meta_set("enc_dek_recovery", enc_dek_recovery["ct"])
    meta_set("recovery_nonce", enc_dek_recovery["nonce"])
    meta_set("recovery_hash", recovery_hash)
    meta_set("setup_done", "1")
    # 多 user：admin
    create_user(username, password, dek, role)
    # JWT secret
    import secrets as _secrets
    jwt_secret = _secrets.token_hex(32)
    meta_set("jwt_secret", jwt_secret)
    return recovery_key, jwt_secret


def migrate_legacy_vault(old_password: str, username: str = "admin") -> int:
    """舊單密碼 vault → 2D：用舊主密碼解鎖 DEK，再建 admin user 包好 DEK。回傳 admin user id。"""
    if count_users() > 0:
        raise RuntimeError("users 已存在，唔使 migrate")
    dek = unlock(old_password)
    if not dek:
        raise PermissionError("舊主密碼唔啱")
    uid = create_user(username, old_password, dek, "admin")
    import secrets as _secrets
    if not meta_get("jwt_secret"):
        meta_set("jwt_secret", _secrets.token_hex(32))
    return uid


# ---------- credentials ----------
def _mask(secret: str) -> str:
    s = secret.strip()
    if len(s) <= 10:
        return s[:2] + "••••" + s[-2:] if len(s) > 4 else "••••"
    return s[:6] + "••••••" + s[-4:]


def add_cred(dek: bytes, name: str, category: str, tags: list, secret: str, expiry: str,
             provider: str = "openai", models: list = None, owner_id: int = None,
             priority: int = 0, weight: int = 1, endpoint_base_url: str = "", pricing_json: dict = None) -> int:
    secret_enc = crypto.aead_encrypt(secret.encode("utf-8"), dek)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    # 加密 pricing_json
    if pricing_json is None:
        pricing_json = {}
    pricing_json_bytes = json.dumps(pricing_json, ensure_ascii=False).encode("utf-8")
    pricing_enc = crypto.aead_encrypt(pricing_json_bytes, dek)
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO credentials(name, category, tags, key_hint, enc_secret, secret_nonce, enc_pricing_json, pricing_json_nonce, expiry, provider, models, owner_id, priority, weight, endpoint_base_url, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (name, category, json.dumps(tags, ensure_ascii=False), _mask(secret),
             secret_enc["ct"], secret_enc["nonce"], pricing_enc["ct"], pricing_enc["nonce"], expiry or "", provider, json.dumps(models or [], ensure_ascii=False),
             owner_id, priority, weight, endpoint_base_url or "", now, now),
        )
        return cur.lastrowid


def list_creds(dek: bytes, q: str = "", viewer_id: int = None, is_admin: bool = False):
    with _conn() as c:
        if is_admin or viewer_id is None:
            rows = c.execute("""
                SELECT c.*, u.username AS owner_name
                FROM credentials c LEFT JOIN users u ON c.owner_id = u.id
                ORDER BY c.updated_at DESC
            """).fetchall()
        else:
            rows = c.execute("""
                SELECT c.*, u.username AS owner_name
                FROM credentials c LEFT JOIN users u ON c.owner_id = u.id
                WHERE c.owner_id=? OR c.owner_id IS NULL
                ORDER BY c.updated_at DESC
            """, (viewer_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = json.loads(d["tags"])
        d["models"] = json.loads(d.get("models") or "[]")
        match = True
        if q:
            hay = (d["name"] + " " + d["category"] + " " + " ".join(d["tags"])).lower()
            match = q.lower() in hay
        if match:
            out.append(d)
    return out


def owned_cred_ids(uid: int, is_admin: bool) -> set:
    """返 (uid, role) 可見嘅 credential id 集合。admin=全部；viewer=自己 + owner_id IS NULL。"""
    with _conn() as c:
        if is_admin:
            rows = c.execute("SELECT id FROM credentials").fetchall()
        else:
            rows = c.execute(
                "SELECT id FROM credentials WHERE owner_id=? OR owner_id IS NULL", (uid,)
            ).fetchall()
    return {r["id"] for r in rows}


def get_secret(dek: bytes, cred_id: int) -> str:
    with _conn() as c:
        row = c.execute("SELECT enc_secret, secret_nonce FROM credentials WHERE id=?", (cred_id,)).fetchone()
    if not row:
        raise LookupError("not found")
    return crypto.aead_decrypt({"nonce": row["secret_nonce"], "ct": row["enc_secret"]}, dek).decode("utf-8")


def get_cred(cred_id: int) -> dict | None:
    """攞單條 credential 嘅全 row（唔解密 secret），用於 discovery / endpoint 設定。"""
    with _conn() as c:
        row = c.execute("SELECT * FROM credentials WHERE id=?", (cred_id,)).fetchone()
    return dict(row) if row else None


def discover_cred(dek: bytes, cred_id: int) -> dict:
    """對一條 credential 行 endpoint discovery：decrypt secret → probe base URL → 寫返 DB。
    Returns: discover_endpoint() 嘅結果 dict（{ok, kind, models, latency_ms, provider_label, error?}）。
    寫入欄位：endpoint_kind, provider_label, discovered_models(JSON), discovered_at(ISO)。
    discovery 失敗都會更新 discovered_at（前端可顯示「上次嘗試」）。
    """
    import datetime as _dt
    from .proxy import discovery as _disc

    cred = get_cred(cred_id)
    if not cred:
        return {"ok": False, "error": "credential 唔存在"}
    try:
        secret = get_secret(dek, cred_id)
    except LookupError:
        return {"ok": False, "error": "secret 解密失敗（vault 未解鎖或 credential 損壞）"}
    except Exception as e:
        return {"ok": False, "error": f"secret 解密失敗: {type(e).__name__}"}
    # base_url：override > config 預設
    base = (cred.get("endpoint_base_url") or "").strip()
    if not base:
        prov = (cred.get("provider") or "openai").lower()
        if prov == "anthropic":
            base = config.ANTHROPIC_BASE_URL.rstrip("/")
        else:
            base = config.OPENAI_BASE_URL.rstrip("/")
    # 行 discovery
    result = _disc.discover_endpoint(base, secret, provider_hint=cred.get("provider", ""))
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    # 寫返 DB
    try:
        with _conn() as c:
            if result.get("ok"):
                c.execute(
                    """UPDATE credentials SET
                       endpoint_kind=?, provider_label=?, discovered_models=?, discovered_at=?, updated_at=?
                       WHERE id=?""",
                    (result.get("kind") or "", result.get("provider_label") or "",
                     json.dumps(result.get("models") or []),
                     now, now, cred_id),
                )
            else:
                # 失敗都記低 discovered_at（前端顯示「上次嘗試失敗」）
                c.execute(
                    "UPDATE credentials SET discovered_at=?, updated_at=? WHERE id=?",
                    (now, now, cred_id),
                )
    except Exception:
        pass  # discovery 唔可以因為 persist 失敗而炸 caller
    result["discovered_at"] = now
    return result


def write_cred_discovered_models(cred_id: int, models: list) -> None:
    """「測試」掣（/api/vault/validate，existing cid）拉到嘅 model 清單寫入 discovered_models。

    唔使撳第二次「偵測」掣。只寫 discovered_models + discovered_at；失敗（解密/鎖）唔 raise，
    避免拖累 validate。models 空就 caller 自己唔好叫（避免清走既有 discovery）。
    """
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    try:
        with _conn() as c:
            c.execute(
                "UPDATE credentials SET discovered_models=?, discovered_at=?, updated_at=? WHERE id=?",
                (json.dumps(models or []), now, now, cred_id),
            )
    except Exception:
        pass


def update_cred(dek: bytes, cred_id: int, name: str, category: str, tags: list, secret: str, expiry: str,
                provider: str = "openai", models: list = None, owner_id: int = None,
                priority: int = 0, weight: int = 1, endpoint_base_url: str = "", pricing_json: dict = None) -> None:
    secret_enc = crypto.aead_encrypt(secret.encode("utf-8"), dek)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    if owner_id is None:
        # 保留原有 owner
        with _conn() as c:
            cur = c.execute("SELECT owner_id FROM credentials WHERE id=?", (cred_id,)).fetchone()
            owner_id = cur["owner_id"] if cur else None
    # endpoint_base_url 若 caller 傳空字串 = 保留 DB 內嘅值（避免 API 端空字串被當成「清空」）
    if endpoint_base_url == "":
        with _conn() as c:
            row = c.execute("SELECT endpoint_base_url FROM credentials WHERE id=?", (cred_id,)).fetchone()
            endpoint_base_url = row["endpoint_base_url"] if row else ""
    # 加密 pricing_json
    if pricing_json is None:
        pricing_enc_ct = ""
        pricing_enc_nonce = ""
    else:
        pricing_json_bytes = json.dumps(pricing_json, ensure_ascii=False).encode("utf-8")
        pricing_enc = crypto.aead_encrypt(pricing_json_bytes, dek)
        pricing_enc_ct = pricing_enc["ct"]
        pricing_enc_nonce = pricing_enc["nonce"]
    with _conn() as c:
        c.execute(
            "UPDATE credentials SET name=?, category=?, tags=?, key_hint=?, enc_secret=?, secret_nonce=?, enc_pricing_json=?, pricing_json_nonce=?, expiry=?, provider=?, models=?, owner_id=?, priority=?, weight=?, endpoint_base_url=?, updated_at=? WHERE id=?",
            (name, category, json.dumps(tags, ensure_ascii=False), _mask(secret),
             secret_enc["ct"], secret_enc["nonce"], pricing_enc_ct, pricing_enc_nonce,
             expiry or "", provider, json.dumps(models or [], ensure_ascii=False),
             owner_id, priority, weight, endpoint_base_url or "", now, cred_id),
        )


# ---------- pricing_json helper (Phase 3.2) ----------


def get_cred_pricing(dek: bytes, cred_id: int) -> dict:
    """Decrypt and return pricing_json for a credential."""
    with _conn() as c:
        row = c.execute("SELECT enc_pricing_json, pricing_json_nonce FROM credentials WHERE id=?", (cred_id,)).fetchone()
    if not row or not row[0]:
        return {}
    try:
        bundle = {"nonce": row[1], "ct": row[0]}
        decrypted_bytes = crypto.aead_decrypt(bundle, dek)
        return json.loads(decrypted_bytes.decode("utf-8"))
    except Exception:
        return {}


def set_cred_pricing(dek: bytes, cred_id: int, pricing_json: dict) -> None:
    """Encrypt and store pricing_json for a credential."""
    if pricing_json is None:
        pricing_json = {}
    pricing_json_bytes = json.dumps(pricing_json, ensure_ascii=False).encode("utf-8")
    enc = crypto.aead_encrypt(pricing_json_bytes, dek)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            "UPDATE credentials SET enc_pricing_json=?, pricing_json_nonce=?, updated_at=? WHERE id=?",
            (enc["ct"], enc["nonce"], now, cred_id),
        )



def set_cred_routing(cred_id: int, priority: int = None, weight: int = None):
    """針對性更新路由欄（priority / weight），唔掂其他欄位（避免 require 全 record 而掟走值）。"""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        if priority is not None and weight is not None:
            c.execute("UPDATE credentials SET priority=?, weight=?, updated_at=? WHERE id=?",
                      (priority, weight, now, cred_id))
        elif priority is not None:
            c.execute("UPDATE credentials SET priority=?, updated_at=? WHERE id=?",
                      (priority, now, cred_id))
        elif weight is not None:
            c.execute("UPDATE credentials SET weight=?, updated_at=? WHERE id=?",
                      (weight, now, cred_id))


def load_active_keys(dek: bytes) -> list:
    """解密載入所有未過期、enabled 嘅 key 明文（只留 memory；micro-contract #3）。"""
    rows = list_creds(dek)
    today = dt.date.today().isoformat()
    keys = []
    for r in rows:
        expiry = r.get("expiry") or ""
        if expiry and expiry < today:
            continue
        try:
            secret = get_secret(dek, r["id"])
        except Exception:
            continue
        pricing = get_cred_pricing(dek, r["id"])
        keys.append({
            "id": r["id"],
            "name": r["name"],
            "provider": r.get("provider") or "openai",
            "secret": secret,
            "models": r.get("models") or [],
            "priority": r.get("priority", 0),
            "weight": r.get("weight", 1),
            # Phase 2.5-ext：endpoint discovery fields
            "endpoint_base_url": r.get("endpoint_base_url") or "",
            "endpoint_kind": r.get("endpoint_kind") or "",
            "provider_label": r.get("provider_label") or "",
            # Phase 3.2：per-cred pricing override
            "pricing_json": pricing,
        })
    return keys


def list_provider_models() -> list:
    """供 /v1/models 用，只讀 provider/model 元數據，唔解密 secret。"""
    with _conn() as c:
        rows = c.execute("SELECT provider, models FROM credentials").fetchall()
    out = []
    for r in rows:
        out.append({"provider": r["provider"], "models": json.loads(r["models"] or "[]")})
    return out




def delete_cred(cred_id: int):
    with _conn() as c:
        c.execute("DELETE FROM credentials WHERE id=?", (cred_id,))


# ---------- search（Phase 3：跨 credential / agent / event 搜尋，metadata-only）----------
def search(q: str = "", type_: str = "all", limit: int = 20, offset: int = 0):
    q = (q or "").strip().lower()
    out = []
    with _conn() as c:
        if type_ in ("all", "credential"):
            rows = c.execute("""
                SELECT 'credential' AS src, id AS row_id, name AS title, category, tags, provider, updated_at
                FROM credentials
                ORDER BY updated_at DESC
            """).fetchall()
            for r in rows:
                if not q:
                    out.append(dict(r))
                    continue
                hay = " ".join([
                    r["title"] or "",
                    r["category"] or "",
                    r["provider"] or "",
                    r["tags"] or "",
                ]).lower()
                if q in hay:
                    out.append(dict(r))
        if type_ in ("all", "agent"):
            rows = c.execute("""
                SELECT 'agent' AS src, id AS row_id, name AS title, type AS category,
                       status AS provider, '' AS tags, updated_at
                FROM agents
                ORDER BY updated_at DESC
            """).fetchall()
            for r in rows:
                if not q:
                    out.append(dict(r))
                    continue
                hay = " ".join([
                    r["title"] or "",
                    r["category"] or "",
                    r["provider"] or "",
                ]).lower()
                if q in hay:
                    out.append(dict(r))
        if type_ in ("all", "event"):
            rows = c.execute("""
                SELECT 'event' AS src, id AS row_id, event AS title, category,
                       provider, agent_id AS tags, ts AS updated_at
                FROM events
                ORDER BY ts DESC
            """).fetchall()
            for r in rows:
                if not q:
                    out.append(dict(r))
                    continue
                hay = " ".join([
                    r["title"] or "",
                    r["category"] or "",
                    r["provider"] or "",
                    str(r["tags"] or ""),
                ]).lower()
                if q in hay:
                    out.append(dict(r))
    total = len(out)
    out = out[offset : offset + limit]
    return {"total": total, "items": out}


# ---------- agents（PRD §3 1.8 IDE 連接狀態；Phase 1 手動新增 + 狀態監控）----------
def add_agent(name, type_, api_base_url="", config_path="", credential_id=None,
              discovered_models="[]") -> int:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO agents(name, type, api_base_url, config_path, credential_id, status, discovered_models, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (name, type_, api_base_url, config_path, credential_id, "pending", discovered_models, now, now),
        )
        return cur.lastrowid


def list_agents() -> list:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM agents ORDER BY updated_at DESC").fetchall()]


def get_agent(aid: int):
    with _conn() as c:
        return c.execute("SELECT * FROM agents WHERE id=?", (aid,)).fetchone()


def update_agent(aid: int, **fields):
    allowed = {"name", "type", "api_base_url", "config_path", "credential_id",
               "status", "last_seen", "discovered_models"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    with _conn() as c:
        c.execute(
            f"UPDATE agents SET {sets}, updated_at=? WHERE id=?",
            tuple(fields.values()) + (dt.datetime.now(dt.timezone.utc).isoformat(), aid),
        )


def delete_agent(aid: int):
    with _conn() as c:
        c.execute("DELETE FROM agents WHERE id=?", (aid,))


# ---------- agents per-agent token（Phase 2 後段：per-agent 歸因）----------
# in-memory 快取：sha256_hex -> agent_id；開機 + 每次 rotate/revoke 時 reload，
# 避免每次 proxy request 掃 DB。只存 hash，唔存 plaintext（沿用 proxy_token micro-contract #1）。
_AGENT_TOKENS: dict = {}


def reload_agent_tokens():
    """掹返 agents.token_hash 入記憶體 map（開機 + rotate/revoke 後呼叫）。"""
    global _AGENT_TOKENS
    _AGENT_TOKENS = {}
    with _conn() as c:
        for r in c.execute(
            "SELECT id, token_hash FROM agents WHERE token_hash IS NOT NULL AND token_hash <> ''"
        ).fetchall():
            _AGENT_TOKENS[r["token_hash"]] = r["id"]


def rotate_agent_token(aid: int) -> tuple[str, str]:
    """生成 per-agent token（reuse crypto.gen_proxy_token），存 hash，plaintext 只返一次。"""
    plaintext, h = crypto.gen_proxy_token()
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        c.execute("UPDATE agents SET token_hash=?, updated_at=? WHERE id=?", (h, now, aid))
    reload_agent_tokens()
    return plaintext, h


def get_agent_token_hash(aid: int) -> Optional[str]:
    with _conn() as c:
        row = c.execute("SELECT token_hash FROM agents WHERE id=?", (aid,)).fetchone()
    return row["token_hash"] if row else None


def clear_agent_token(aid: int):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        c.execute("UPDATE agents SET token_hash=NULL, updated_at=? WHERE id=?", (now, aid))
    reload_agent_tokens()


def resolve_agent_token(plaintext: str) -> Optional[int]:
    """sha256(plaintext) 對快取 map 比對（constant-time），命中返 agent_id，否則 None。
    畸形 token（非 hex）直接當 None 處理，避免 proxy_guard 因此 500。"""
    try:
        h = crypto.hash_proxy_token(plaintext)
    except Exception:
        return None
    for stored, aid in _AGENT_TOKENS.items():
        if hmac.compare_digest(stored, h):
            return aid
    return None


# ---------- Service Token（Phase 2E：M2M 長期憑證）----------
# 第三種憑證類型，同人類 JWT / per-agent proxy token 各自獨立：
#   人類 JWT        → 有 15 分鐘閒置自鎖，會攞到 DEK（可解密 secret）
#   per-agent token → 只行 /v1/* proxy，用嚟歸因
#   service token   → 只行 /api 讀取類 + webhook，**永不攞 DEK**，所以豁免 idle-lock
# 安全契約沿用 proxy_token micro-contract #1：32-byte CSPRNG、只存 sha256、constant-time 比較。

# 全部可授權 scope（白名單，唔在名單內嘅 scope 一律拒收）
SCOPES: set = {
    "health:read",
    "metrics:read",
    "metrics:write",
    "dashboard:read",
    "budget:read",
    "agents:read",
    "users:read",
    "webhook:send",
    "webhook:receive",
}

# 人類角色映射（admin 全開；viewer 只讀）
ADMIN_SCOPES: set = set(SCOPES)
READONLY_SCOPES: set = {
    "health:read",
    "metrics:read",
    "metrics:write",
    "dashboard:read",
    "budget:read",
    "agents:read",
    "users:read",
}

# 每個 integration 一條 token + 最小權限（用戶 2026-08-14 確認）
INTEGRATION_SCOPES: dict = {
    # ToolJet：純讀，畀 Agent 面板 / 報表用；唔可以改 vault / users / agent 設定
    "tooljet": [
        "health:read",
        "metrics:read",
        "dashboard:read",
        "budget:read",
        "agents:read",
        "users:read",
    ],
    # WorkBuddy：讀 + webhook 收發
    "workbuddy": [
        "health:read",
        "metrics:read",
        "dashboard:read",
        "agents:read",
        "webhook:send",
        "webhook:receive",
    ],
    # 自訂：預設淨係 health:read，要開權限就顯式傳 scopes
    "custom": ["health:read"],
}

# in-memory 快取：sha256_hex -> {id, name, integration, scopes(set), expiry}
# 開機 + 每次 create/update/revoke/delete 後 reload，避免每個 request 掃 DB。
_SERVICE_TOKENS: dict = {}


def normalize_scopes(scopes, integration: str = "custom") -> list:
    """過濾非法 scope；空 / None 就跟 integration 預設。回傳排序好嘅 list。"""
    if scopes is None:
        scopes = INTEGRATION_SCOPES.get(integration, INTEGRATION_SCOPES["custom"])
    if isinstance(scopes, str):
        scopes = [s.strip() for s in scopes.split(",")]
    clean = {s for s in scopes if s in SCOPES}
    if not clean:
        clean = set(INTEGRATION_SCOPES.get(integration, INTEGRATION_SCOPES["custom"]))
    return sorted(clean)


def _svc_expired(expiry: str) -> bool:
    """expiry 空 = 永不過期；否則 YYYY-MM-DD，過咗當日就失效。"""
    if not expiry:
        return False
    try:
        return dt.date.fromisoformat(expiry[:10]) < dt.date.today()
    except Exception:
        return False


def reload_service_tokens():
    """掹返 active service_tokens 入記憶體 map（開機 + 任何寫入後呼叫）。"""
    global _SERVICE_TOKENS
    fresh = {}
    with _conn() as c:
        rows = c.execute(
            "SELECT id, name, integration, token_hash, scopes, expiry "
            "FROM service_tokens WHERE active=1 AND token_hash <> ''"
        ).fetchall()
    for r in rows:
        if _svc_expired(r["expiry"] or ""):
            continue
        try:
            scopes = set(json.loads(r["scopes"] or "[]"))
        except Exception:
            scopes = set()
        fresh[r["token_hash"]] = {
            "id": r["id"],
            "name": r["name"],
            "integration": r["integration"],
            "scopes": scopes,
            "expiry": r["expiry"] or "",
        }
    _SERVICE_TOKENS = fresh


def create_service_token(name: str, integration: str = "custom",
                         scopes=None, expiry: str = "") -> tuple[str, int]:
    """新增一條 service token。回傳 (plaintext, id)；plaintext 只此一次，之後只剩 hash。"""
    name = (name or "").strip() or f"{integration}-token"
    integration = (integration or "custom").strip().lower()
    scope_list = normalize_scopes(scopes, integration)
    plaintext, h = crypto.gen_proxy_token()
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO service_tokens(name, integration, token_hash, prefix, scopes, "
            "active, expiry, use_count, created_at, updated_at) "
            "VALUES(?,?,?,?,?,1,?,0,?,?)",
            (name, integration, h, plaintext[:8], json.dumps(scope_list),
             expiry or "", now, now),
        )
        sid = cur.lastrowid
    reload_service_tokens()
    return plaintext, sid


def list_service_tokens() -> list:
    """列表（永遠唔會回 token_hash / plaintext）。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT id, name, integration, prefix, scopes, active, expiry, "
            "last_used, use_count, created_at, updated_at "
            "FROM service_tokens ORDER BY id DESC"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["scopes"] = json.loads(d.get("scopes") or "[]")
        except Exception:
            d["scopes"] = []
        d["active"] = bool(d["active"])
        d["expired"] = _svc_expired(d.get("expiry") or "")
        out.append(d)
    return out


def get_service_token(sid: int) -> Optional[dict]:
    with _conn() as c:
        r = c.execute(
            "SELECT id, name, integration, prefix, scopes, active, expiry, "
            "last_used, use_count, created_at, updated_at FROM service_tokens WHERE id=?",
            (sid,),
        ).fetchone()
    if not r:
        return None
    d = dict(r)
    try:
        d["scopes"] = json.loads(d.get("scopes") or "[]")
    except Exception:
        d["scopes"] = []
    d["active"] = bool(d["active"])
    d["expired"] = _svc_expired(d.get("expiry") or "")
    return d


def update_service_token(sid: int, **fields) -> Optional[dict]:
    """可改 name / scopes / active / expiry。改唔到 token 本體（要換就 delete + create）。"""
    allowed = {"name", "scopes", "active", "expiry"}
    fields = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not fields:
        return get_service_token(sid)
    cur = get_service_token(sid)
    if not cur:
        return None
    if "scopes" in fields:
        fields["scopes"] = json.dumps(normalize_scopes(fields["scopes"], cur["integration"]))
    if "active" in fields:
        fields["active"] = 1 if fields["active"] else 0
    sets = ", ".join(f"{k}=?" for k in fields)
    with _conn() as c:
        c.execute(
            f"UPDATE service_tokens SET {sets}, updated_at=? WHERE id=?",
            tuple(fields.values()) + (dt.datetime.now(dt.timezone.utc).isoformat(), sid),
        )
    reload_service_tokens()
    return get_service_token(sid)


def revoke_service_token(sid: int) -> bool:
    """軟撤銷：active=0，即時失效但保留審計紀錄。"""
    with _conn() as c:
        cur = c.execute(
            "UPDATE service_tokens SET active=0, updated_at=? WHERE id=?",
            (dt.datetime.now(dt.timezone.utc).isoformat(), sid),
        )
        changed = cur.rowcount > 0
    reload_service_tokens()
    return changed


def delete_service_token(sid: int) -> bool:
    """硬刪除（連紀錄一齊清）。"""
    with _conn() as c:
        cur = c.execute("DELETE FROM service_tokens WHERE id=?", (sid,))
        changed = cur.rowcount > 0
    reload_service_tokens()
    return changed


def resolve_service_token(plaintext: str) -> Optional[dict]:
    """sha256(plaintext) 對快取 map constant-time 比對。
    命中返 {id, name, integration, scopes(set)}；畸形 / 撤銷 / 過期一律 None。"""
    if not plaintext:
        return None
    try:
        h = crypto.hash_proxy_token(plaintext)
    except Exception:
        return None
    for stored, info in _SERVICE_TOKENS.items():
        if hmac.compare_digest(stored, h):
            if _svc_expired(info.get("expiry") or ""):
                return None
            return dict(info)
    return None


def touch_service_token(sid: int):
    """記錄最後使用時間 + 累計次數（best-effort，唔應該因為統計失敗而阻塞請求）。"""
    try:
        with _conn() as c:
            c.execute(
                "UPDATE service_tokens SET last_used=?, use_count=use_count+1 WHERE id=?",
                (dt.datetime.now(dt.timezone.utc).isoformat(), sid),
            )
    except Exception:
        pass


# ---------- Webhook（Phase 2E：webhook:send / webhook:receive 範圍落地）----------
# 設計：admin 先喺 /api/webhooks 註冊 subscriber（URL + 事件 + secret）；
# 之後 service token（workbuddy）用 webhook:send 觸發向 subscriber 派送、
# 用 webhook:receive 入站事件。SSRF 安全：send 淨係去已註冊 subscriber
# （建立時已驗證 http/https），token 唔可以指定 arbitrary URL。
_WEBHOOK_EVENTS_LIMIT = 200


def _valid_webhook_url(url: str) -> bool:
    """只接受 http/https，防 file:// / gopher:// 等 SSRF 向量。"""
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def create_webhook_subscriber(name: str, url: str, events=None, secret: str = "") -> int:
    if not _valid_webhook_url(url):
        raise ValueError("webhook url 必須係 http:// 或 https://")
    name = (name or "").strip() or "webhook"
    events = [e for e in (events or []) if isinstance(e, str)]
    if not secret:
        secret = crypto.gen_proxy_token()[0]  # 32-byte hex，做 HMAC key
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO webhook_subscribers(name, url, events, secret, active, "
            "failure_count, created_at, updated_at) VALUES(?,?,?,?,1,0,?,?)",
            (name, url, json.dumps(events), secret, now, now),
        )
        wid = cur.lastrowid
    return wid


def list_webhook_subscribers() -> list:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, name, url, events, active, failure_count, last_delivered, "
            "last_status, created_at, updated_at FROM webhook_subscribers ORDER BY id DESC"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["events"] = json.loads(d.get("events") or "[]")
        except Exception:
            d["events"] = []
        d["active"] = bool(d["active"])
        out.append(d)
    return out


def get_webhook_subscriber(wid: int) -> Optional[dict]:
    with _conn() as c:
        r = c.execute(
            "SELECT id, name, url, events, secret, active, failure_count, last_delivered, "
            "last_status, created_at, updated_at FROM webhook_subscribers WHERE id=?",
            (wid,),
        ).fetchone()
    if not r:
        return None
    d = dict(r)
    try:
        d["events"] = json.loads(d.get("events") or "[]")
    except Exception:
        d["events"] = []
    d["active"] = bool(d["active"])
    return d


def update_webhook_subscriber(wid: int, **fields) -> Optional[dict]:
    allowed = {"name", "url", "events", "active"}
    fields = {k: v for k, v in fields.items() if k in allowed and v is not None}
    cur = get_webhook_subscriber(wid)
    if not cur:
        return None
    if "url" in fields and not _valid_webhook_url(fields["url"]):
        raise ValueError("webhook url 必須係 http:// 或 https://")
    if "events" in fields:
        fields["events"] = json.dumps([e for e in fields["events"] if isinstance(e, str)])
    if "active" in fields:
        fields["active"] = 1 if fields["active"] else 0
    if not fields:
        return cur
    sets = ", ".join(f"{k}=?" for k in fields)
    with _conn() as c:
        c.execute(
            f"UPDATE webhook_subscribers SET {sets}, updated_at=? WHERE id=?",
            tuple(fields.values()) + (dt.datetime.now(dt.timezone.utc).isoformat(), wid),
        )
    return get_webhook_subscriber(wid)


def delete_webhook_subscriber(wid: int) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM webhook_subscribers WHERE id=?", (wid,))
        return cur.rowcount > 0


def record_webhook_delivery(wid: int, ok: bool, status: Optional[int]):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            "UPDATE webhook_subscribers SET last_delivered=?, last_status=?, "
            "failure_count=failure_count + ? WHERE id=?",
            (now, status, 0 if ok else 1, wid),
        )


def log_webhook_event(direction: str, source: str, event: str,
                      payload=None, status: str = "", detail: str = "",
                      delivered_at: str = "") -> int:
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        blob = json.dumps(payload, ensure_ascii=False)
    except Exception:
        blob = str(payload)
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO webhook_events(direction, source, event, payload, status, detail, "
            "delivered_at, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (direction, source or "", event or "", blob, status or "", detail or "",
             delivered_at or "", now),
        )
        return cur.lastrowid


def list_webhook_events(limit: int = _WEBHOOK_EVENTS_LIMIT) -> list:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, direction, source, event, payload, status, detail, delivered_at, created_at "
            "FROM webhook_events ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload") or "{}")
        except Exception:
            pass
        out.append(d)
    return out


# ---------- 統計 ----------
def stats_total() -> int:
    with _conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM credentials").fetchone()["n"]


def stats_expiring(days: int = 30) -> int:
    cutoff = (dt.date.today() + dt.timedelta(days=days)).isoformat()
    today = dt.date.today().isoformat()
    with _conn() as c:
        rows = c.execute("SELECT expiry FROM credentials WHERE expiry <> ''").fetchall()
    n = 0
    for r in rows:
        e = r["expiry"]
        if e <= cutoff:  # 包括已過期（e < today 都 <= cutoff）
            n += 1
    return n


# ---------- 備份 / 還原 ----------
def export_backup() -> dict:
    """匯出加密快照（密文 + meta）。key 仍然係加密嘅，安全。"""
    with _conn() as c:
        creds = [dict(r) for r in c.execute("SELECT * FROM credentials").fetchall()]
        meta = {k: meta_get(k) for k in ("salt", "enc_dek", "dek_nonce", "enc_dek_recovery",
                                        "recovery_nonce", "recovery_hash", "setup_done")}
    return {"version": 1, "meta": meta, "credentials": creds}


def import_backup(data: dict):
    m = data.get("meta", {})
    for k, v in m.items():
        if v is not None:
            meta_set(k, v)
    with _conn() as c:
        c.execute("DELETE FROM credentials")
        for cr in data.get("credentials", []):
            # round-trip 必須保留 provider / models（F19：舊版漏咗兩欄 → 匯入後 provider 變預設 openai、models 變空）
            c.execute(
                """INSERT INTO credentials(id, name, category, tags, key_hint, enc_secret, secret_nonce, expiry, provider, models, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cr["id"], cr["name"], cr["category"], cr["tags"], cr["key_hint"],
                 cr["enc_secret"], cr["secret_nonce"], cr["expiry"],
                 cr.get("provider", "openai"), cr.get("models", "[]"),
                 cr["created_at"], cr["updated_at"]),
            )

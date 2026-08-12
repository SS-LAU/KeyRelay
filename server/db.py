"""KeyRelay 鑰驛 — SQLite 資料層 + 保管庫高階操作。

所有 credential 嘅 secret 都用 DEK(AES-256-GCM) 加密後先落碟；
DEK 本身用 KEK 包住落碟，KEK 唔留碟；DEK 只存在解鎖後嘅記憶體。
"""
import json
import sqlite3
import datetime as dt

from . import config, crypto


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
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        # 1b 擴展欄位（idempotent）
        _add_col(c, "credentials", "provider", "TEXT NOT NULL DEFAULT 'openai'")
        _add_col(c, "credentials", "models", "TEXT NOT NULL DEFAULT '[]'")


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
    """驗證主密碼，成功回傳 DEK（記憶體用），失敗回傳 None。"""
    salt_b = crypto._unb64(meta_get("salt"))
    enc_dek = {"nonce": meta_get("dek_nonce"), "ct": meta_get("enc_dek")}
    kek = crypto.derive_kek(password.encode("utf-8"), salt_b)
    try:
        return crypto.aead_decrypt(enc_dek, kek)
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


# ---------- credentials ----------
def _mask(secret: str) -> str:
    s = secret.strip()
    if len(s) <= 10:
        return s[:2] + "••••" + s[-2:] if len(s) > 4 else "••••"
    return s[:6] + "••••••" + s[-4:]


def add_cred(dek: bytes, name: str, category: str, tags: list, secret: str, expiry: str,
             provider: str = "openai", models: list = None) -> int:
    enc = crypto.aead_encrypt(secret.encode("utf-8"), dek)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO credentials(name, category, tags, key_hint, enc_secret, secret_nonce, expiry, provider, models, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (name, category, json.dumps(tags, ensure_ascii=False), _mask(secret),
             enc["ct"], enc["nonce"], expiry or "", provider, json.dumps(models or [], ensure_ascii=False), now, now),
        )
        return cur.lastrowid


def list_creds(dek: bytes, q: str = ""):
    with _conn() as c:
        rows = c.execute("SELECT * FROM credentials ORDER BY updated_at DESC").fetchall()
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


def get_secret(dek: bytes, cred_id: int) -> str:
    with _conn() as c:
        row = c.execute("SELECT enc_secret, secret_nonce FROM credentials WHERE id=?", (cred_id,)).fetchone()
    if not row:
        raise LookupError("not found")
    return crypto.aead_decrypt({"nonce": row["secret_nonce"], "ct": row["enc_secret"]}, dek).decode("utf-8")


def update_cred(dek: bytes, cred_id: int, name: str, category: str, tags: list, secret: str, expiry: str,
                provider: str = "openai", models: list = None):
    enc = crypto.aead_encrypt(secret.encode("utf-8"), dek)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            """UPDATE credentials SET name=?, category=?, tags=?, key_hint=?, enc_secret=?, secret_nonce=?, expiry=?, provider=?, models=?, updated_at=?
               WHERE id=?""",
            (name, category, json.dumps(tags, ensure_ascii=False), _mask(secret),
             enc["ct"], enc["nonce"], expiry or "", provider, json.dumps(models or [], ensure_ascii=False), now, cred_id),
        )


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
        keys.append({
            "id": r["id"],
            "name": r["name"],
            "provider": r.get("provider") or "openai",
            "secret": secret,
            "models": r.get("models") or [],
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

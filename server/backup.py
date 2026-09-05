"""B4 · WebDAV 加密備份（默認關、用家自配）。

威脅模型
--------
`db.export_backup()` 匯出嘅快照入面有 `enc_dek`（加密咗嘅 DEK）、`dek_nonce` 同
`salt`——即係「加密資料 + 解鎖材料」成套。若直接放上第三方 WebDAV（Nextcloud /
Synology / 公有雲），對方只要再攞到 master password 就可以解開全部憑證。

所以本模組加**第二層加密**（獨立 passphrase → Argon2id → AES-256-GCM）：
  - WebDAV 憑證（url/user/pass）同備份 passphrase 係兩套嘢，分開配置
  - **冇 passphrase 一律拒絕上傳**——寧可唔備份，都唔上傳未加密快照
  - 遠端只會見到一個唔透明嘅 `.krb` 容器（salt / nonce / ct 全 base64）

容器格式（JSON，transport-friendly）：
  {"v":1,"app":"keyrelay","alg":"AES-256-GCM","kdf":"argon2id",
   "kdf_params":{...},"salt":b64,"nonce":b64,"ct":b64,"created_at":ISO}

傳輸用 httpx（requirements 已有），WebDAV 方法：MKCOL / PUT / PROPFIND / GET / DELETE。
所有傳輸函式都收 optional `client`，方便測試注入 `httpx.MockTransport`。
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from urllib.parse import quote, unquote

import httpx

from . import config, crypto, db

CONTAINER_VERSION = 1
FILE_EXT = ".krb"
_DAV = "{DAV:}"

# 最近一次備份結果（status 端點用；只放元數據，唔放任何密文 / 密鑰）
_LAST_RESULT: dict = {}


class BackupError(RuntimeError):
    """備份流程失敗（設定唔齊 / 傳輸失敗 / 解密失敗 / 還原未確認）。"""


def _b64(b: bytes) -> str:
    import base64
    return base64.b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    import base64
    return base64.b64decode(s)


# ------------------------------------------------------------------ 設定狀態

def is_enabled() -> bool:
    return config.WEBDAV_BACKUP_ENABLED


def is_configured() -> bool:
    """最基本可用條件：有 url + 有 passphrase。"""
    return bool(config.WEBDAV_URL and config.BACKUP_PASSPHRASE)


def _origin(url: str) -> str:
    """淨留 scheme://host——path 可能含 token / 用戶目錄，唔好外洩。"""
    if not url:
        return ""
    parts = url.split("//", 1)
    if len(parts) == 2:
        return f"{parts[0]}//{parts[1].split('/', 1)[0]}"
    return url.split("/", 1)[0]


def config_status() -> dict:
    """畀 status 端點用。**絕對唔可以**漏 url 密碼、passphrase 或任何密文。"""
    return {
        "enabled": config.WEBDAV_BACKUP_ENABLED,
        "configured": is_configured(),
        "url": _origin(config.WEBDAV_URL),
        "remote_dir": config.WEBDAV_REMOTE_DIR,
        "has_username": bool(config.WEBDAV_USERNAME),
        "has_password": bool(config.WEBDAV_PASSWORD),
        "has_passphrase": bool(config.BACKUP_PASSPHRASE),
        "scheduled": config.WEBDAV_BACKUP_SCHEDULED,
        "interval": config.WEBDAV_BACKUP_INTERVAL,
        "keep": config.WEBDAV_KEEP,
        "last_result": dict(_LAST_RESULT),
    }


def _set_last_result(res: dict) -> None:
    global _LAST_RESULT
    _LAST_RESULT = res


# ------------------------------------------------------------------ 加解密

def encrypt_backup(payload: dict, passphrase: str) -> bytes:
    """payload → 加密容器（bytes）。冇 passphrase 直接拒絕。"""
    if not passphrase:
        raise BackupError("必須提供備份 passphrase（拒絕產生未加密快照）")
    salt = crypto.gen_salt()
    key = crypto.derive_kek(passphrase.encode("utf-8"), salt)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    bundle = crypto.aead_encrypt(raw, key)
    container = {
        "v": CONTAINER_VERSION,
        "app": "keyrelay",
        "alg": "AES-256-GCM",
        "kdf": "argon2id",
        "kdf_params": {
            "time_cost": config.ARGON_TIME_COST,
            "memory_cost": config.ARGON_MEM_COST,
            "parallelism": config.ARGON_PARALLELISM,
            "hash_len": config.ARGON_HASH_LEN,
        },
        "salt": _b64(salt),
        "nonce": bundle["nonce"],
        "ct": bundle["ct"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return json.dumps(container, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decrypt_backup(blob: bytes, passphrase: str) -> dict:
    """加密容器 → payload。passphrase 錯 / 內容被改動 → BackupError（GCM 認證失敗）。"""
    try:
        c = json.loads(blob)
    except Exception:
        raise BackupError("備份容器唔係合法 JSON")
    if not isinstance(c, dict) or c.get("app") != "keyrelay":
        raise BackupError("唔係 KeyRelay 備份容器")
    if int(c.get("v", 0)) != CONTAINER_VERSION:
        raise BackupError(f"唔支援嘅備份容器版本：{c.get('v')}")
    if not passphrase:
        raise BackupError("必須提供備份 passphrase")
    try:
        key = crypto.derive_kek(passphrase.encode("utf-8"), _unb64(c["salt"]))
        raw = crypto.aead_decrypt({"nonce": c["nonce"], "ct": c["ct"]}, key)
    except BackupError:
        raise
    except Exception:
        # GCM tag 認證失敗 ── passphrase 唔啱，或者密文被改過
        raise BackupError("解密失敗：passphrase 唔啱，或備份檔已被改動")
    try:
        return json.loads(raw)
    except Exception:
        raise BackupError("解密後嘅內容唔係合法 JSON")


def backup_filename() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"keyrelay-backup-{ts}{FILE_EXT}"


# ------------------------------------------------------------------ WebDAV 傳輸

def _client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    auth = (config.WEBDAV_USERNAME, config.WEBDAV_PASSWORD) if config.WEBDAV_USERNAME else None
    return httpx.Client(
        auth=auth,
        verify=config.WEBDAV_VERIFY_TLS,
        timeout=30.0,
        transport=transport,
        follow_redirects=False,
    )


def remote_dir_url() -> str:
    base = config.WEBDAV_URL.rstrip("/")
    return f"{base}/{config.WEBDAV_REMOTE_DIR.strip('/')}/"


def file_url(name: str) -> str:
    return remote_dir_url() + quote(name)


def ensure_remote_dir(client: httpx.Client) -> None:
    """MKCOL 建遠端目錄；405 = 已存在，當成功。"""
    r = client.request("MKCOL", remote_dir_url())
    if r.status_code not in (200, 201, 204, 405):
        raise BackupError(f"建立遠端目錄失敗：HTTP {r.status_code}")


def upload_backup(blob: bytes, name: str | None = None,
                  client: httpx.Client | None = None) -> dict:
    if not blob:
        raise BackupError("備份內容係空，拒絕上傳")
    name = name or backup_filename()
    own = client is None
    c = client or _client()
    try:
        ensure_remote_dir(c)
        r = c.put(file_url(name), content=blob,
                  headers={"Content-Type": "application/octet-stream"})
        if r.status_code not in (200, 201, 204):
            raise BackupError(f"上傳失敗：HTTP {r.status_code}")
    finally:
        if own:
            c.close()
    return {"ok": True, "name": name, "size": len(blob), "url": file_url(name)}


def _parse_propfind(xml_text: str) -> list:
    """PROPFIND (Depth:1) → [{name,size,last_modified}]，只收 .krb，新嘅行先。"""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise BackupError("PROPFIND 回應唔係合法 XML")
    out = []
    for resp in root.iter(f"{_DAV}response"):
        href_el = resp.find(f"{_DAV}href")
        if href_el is None or not href_el.text:
            continue
        name = unquote(href_el.text.rstrip("/").split("/")[-1])
        if not name.endswith(FILE_EXT):
            continue
        size = 0
        for prop in resp.iter(f"{_DAV}getcontentlength"):
            if prop.text and prop.text.strip().isdigit():
                size = int(prop.text.strip())
        mtime = None
        for prop in resp.iter(f"{_DAV}getlastmodified"):
            mtime = prop.text
        out.append({"name": name, "size": size, "last_modified": mtime})
    out.sort(key=lambda x: x["name"], reverse=True)
    return out


def list_remote(client: httpx.Client | None = None) -> list:
    if not config.WEBDAV_URL:
        raise BackupError("WebDAV 備份設定唔齊（需要 KEYRELAY_WEBDAV_URL）")
    own = client is None
    c = client or _client()
    try:
        r = c.request("PROPFIND", remote_dir_url(), headers={"Depth": "1"})
        if r.status_code == 404:
            return []
        if r.status_code not in (200, 207):
            raise BackupError(f"列出遠端備份失敗：HTTP {r.status_code}")
        return _parse_propfind(r.text)
    finally:
        if own:
            c.close()


def download_backup(name: str, client: httpx.Client | None = None) -> bytes:
    if not name.endswith(FILE_EXT):
        raise BackupError(f"只可以下載 {FILE_EXT} 備份檔")
    if "/" in name or ".." in name:
        raise BackupError("唔合法嘅備份檔名")
    own = client is None
    c = client or _client()
    try:
        r = c.get(file_url(name))
        if r.status_code != 200:
            raise BackupError(f"下載備份失敗：HTTP {r.status_code}")
        return r.content
    finally:
        if own:
            c.close()


def delete_remote(name: str, client: httpx.Client | None = None) -> bool:
    if not name.endswith(FILE_EXT):
        raise BackupError(f"只可以刪除 {FILE_EXT} 備份檔")
    if "/" in name or ".." in name:
        raise BackupError("唔合法嘅備份檔名")
    own = client is None
    c = client or _client()
    try:
        r = c.delete(file_url(name))
        if r.status_code not in (200, 201, 204, 404):
            raise BackupError(f"刪除備份失敗：HTTP {r.status_code}")
        return r.status_code != 404
    finally:
        if own:
            c.close()


def _prune(c: httpx.Client) -> list:
    """保留最新 WEBDAV_KEEP 份，刪走更舊嘅。keep<=0 → 唔清理。"""
    keep = config.WEBDAV_KEEP
    if keep <= 0:
        return []
    files = list_remote(client=c)
    removed = []
    for f in files[keep:]:
        try:
            if delete_remote(f["name"], client=c):
                removed.append(f["name"])
        except BackupError:
            continue
    return removed


# ------------------------------------------------------------------ 編排

def run_backup(client: httpx.Client | None = None) -> dict:
    """做一次完整備份：export → encrypt → upload → 清理舊檔。"""
    if not is_enabled():
        raise BackupError("WebDAV 備份未啟用（設 KEYRELAY_WEBDAV_BACKUP_ENABLED=1）")
    if not is_configured():
        raise BackupError("WebDAV 備份設定唔齊（需要 KEYRELAY_WEBDAV_URL + KEYRELAY_BACKUP_PASSPHRASE）")
    payload = db.export_backup()
    blob = encrypt_backup(payload, config.BACKUP_PASSPHRASE)
    own = client is None
    c = client or _client()
    try:
        res = upload_backup(blob, client=c)
        res["pruned"] = _prune(c)
    except BackupError as e:
        _set_last_result({"ok": False, "error": str(e), "at": time.time()})
        raise
    finally:
        if own:
            c.close()
    _set_last_result({"ok": True, "name": res["name"], "size": res["size"],
                      "pruned": len(res["pruned"]), "at": time.time()})
    return res


def restore_from_remote(name: str, passphrase: str | None = None,
                        client: httpx.Client | None = None,
                        confirm: bool = False) -> dict:
    """由遠端備份還原。**會清空現有全部憑證**，所以必須 confirm=True。"""
    if not confirm:
        raise BackupError("還原會清空現有全部憑證並以備份覆蓋，必須帶 confirm=true")
    if not is_enabled():
        raise BackupError("WebDAV 備份未啟用（設 KEYRELAY_WEBDAV_BACKUP_ENABLED=1）")
    if not is_configured():
        raise BackupError("WebDAV 備份設定唔齊（需要 KEYRELAY_WEBDAV_URL + KEYRELAY_BACKUP_PASSPHRASE）")
    pw = passphrase or config.BACKUP_PASSPHRASE
    blob = download_backup(name, client=client)
    payload = decrypt_backup(blob, pw)
    if not isinstance(payload, dict) or "credentials" not in payload or "meta" not in payload:
        raise BackupError("備份內容缺少 credentials / meta，拒絕還原")
    db.import_backup(payload)
    return {"ok": True, "name": name,
            "restored_credentials": len(payload.get("credentials") or [])}


async def backup_loop() -> None:
    """定時自動備份（要 WEBDAV_BACKUP_SCHEDULED=1 先會喺 lifespan 註冊）。

    同其他排程一樣：單次失敗唔好拖垮 daemon，只記落 last_result。
    """
    while True:
        try:
            run_backup()
        except Exception as e:                      # noqa: BLE001 — 排程唔好因為一次失敗就死
            _set_last_result({"ok": False, "error": str(e), "at": time.time()})
        await asyncio.sleep(max(60.0, config.WEBDAV_BACKUP_INTERVAL))

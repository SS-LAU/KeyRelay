"""B4 · WebDAV 加密備份測試。

安全性質（最緊要）：
  1. 遠端嗰份一定係**加密容器**——唔可以搵到任何明文 secret / enc_dek / 憑證名
  2. **冇 passphrase 一律拒絕**（寧可唔備份，都唔上傳未加密快照）
  3. passphrase 錯 / 密文被改 → GCM 認證失敗 → BackupError
  4. status 端點**唔可以**洩漏 password / passphrase / url path
  5. 備份含 enc_dek → 全部端點 admin-only（viewer / service token → 403）
  6. 還原會清空全部憑證 → 必須 confirm=true

傳輸全部經 `httpx.MockTransport`（FakeDav），唔會真打網絡。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import base64
import json
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from server import config, db
from server import backup as B
from server.main import app

ORIGIN = {"Origin": "http://127.0.0.1:18317"}
PASSPHRASE = "correct horse battery staple"
DAV_URL = "https://dav.example.com/webdav/"


# ------------------------------------------------------------------ helpers

class FakeDav:
    """極簡 WebDAV server：記低 method/url，檔案放 memory。"""

    def __init__(self):
        self.files: dict = {}
        self.extra: list = []          # 非 .krb 檔名（驗過濾）
        self.calls: list = []
        self.dir_created = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, str(request.url)))
        name = unquote(request.url.path).rstrip("/").split("/")[-1]
        m = request.method
        if m == "MKCOL":
            self.dir_created = True
            return httpx.Response(201)
        if m == "PUT":
            self.files[name] = request.content
            return httpx.Response(201)
        if m == "PROPFIND":
            return httpx.Response(207, text=self._propfind())
        if m == "GET":
            if name not in self.files:
                return httpx.Response(404)
            return httpx.Response(200, content=self.files[name])
        if m == "DELETE":
            if name not in self.files:
                return httpx.Response(404)
            del self.files[name]
            return httpx.Response(204)
        return httpx.Response(405)

    def _propfind(self) -> str:
        rows = [self._resp(n, len(b)) for n, b in self.files.items()]
        rows += [self._resp(n, 10) for n in self.extra]
        return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
                '<d:response><d:href>/webdav/keyrelay-backups/</d:href></d:response>'
                + "".join(rows) + "</d:multistatus>")

    @staticmethod
    def _resp(name: str, size: int) -> str:
        return (f'<d:response><d:href>/webdav/keyrelay-backups/{name}</d:href>'
                '<d:propstat><d:prop>'
                f'<d:getcontentlength>{size}</d:getcontentlength>'
                '<d:getlastmodified>Mon, 02 Jan 2026 03:04:05 GMT</d:getlastmodified>'
                '</d:prop></d:propstat></d:response>')

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def fast_kdf(monkeypatch):
    """Argon2 全速（64MiB ×3）會拖慢測試。加密/解密都用同一套 patched 參數，仍然一致。"""
    monkeypatch.setattr(config, "ARGON_TIME_COST", 1)
    monkeypatch.setattr(config, "ARGON_MEM_COST", 8 * 1024)
    monkeypatch.setattr(config, "ARGON_PARALLELISM", 1)


@pytest.fixture
def webdav_cfg(monkeypatch):
    monkeypatch.setattr(config, "WEBDAV_BACKUP_ENABLED", True)
    monkeypatch.setattr(config, "WEBDAV_URL", DAV_URL)
    monkeypatch.setattr(config, "WEBDAV_REMOTE_DIR", "keyrelay-backups")
    monkeypatch.setattr(config, "BACKUP_PASSPHRASE", PASSPHRASE)
    monkeypatch.setattr(config, "WEBDAV_KEEP", 0)      # 預設唔 prune，避免干擾其他斷言


def _setup_admin(c):
    r = c.post("/api/setup", json={"password": "TestAdmin123", "confirm": "TestAdmin123",
                                    "username": "admin"}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['session']}", "Origin": ORIGIN["Origin"]}


def _create_viewer(c, h, username="bob"):
    r = c.post("/api/users", json={"username": username, "password": "ViewerPass1",
                                    "role": "viewer"}, headers=h)
    assert r.status_code == 200, r.text
    lg = c.post("/api/login", json={"username": username, "password": "ViewerPass1"},
                headers=ORIGIN).json()
    return {**ORIGIN, "Authorization": f"Bearer {lg['session']}"}


def _add_cred(c, h, **over):
    payload = {"name": "k", "category": "OpenAI", "tags": ["prod"], "secret": "sk-test-123",
               "expiry": "2026-12-01", "provider": "openai", "models": ["gpt-4o"]}
    payload.update(over)
    r = c.post("/api/vault", json=payload, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _client():
    return TestClient(app, base_url="http://127.0.0.1:18317")


# ------------------------------------------------------------------ 加解密

def test_encrypt_decrypt_roundtrip(fast_kdf):
    payload = {"version": 1, "meta": {"salt": "abc"},
               "credentials": [{"id": 1, "name": "k"}]}
    blob = B.encrypt_backup(payload, PASSPHRASE)
    assert B.decrypt_backup(blob, PASSPHRASE) == payload


def test_wrong_passphrase_rejected(fast_kdf):
    blob = B.encrypt_backup({"a": 1}, PASSPHRASE)
    with pytest.raises(B.BackupError):
        B.decrypt_backup(blob, "wrong-passphrase")


def test_tampered_ciphertext_rejected(fast_kdf):
    """GCM tag 要擋到被改動嘅密文。"""
    blob = B.encrypt_backup({"a": 1}, PASSPHRASE)
    c = json.loads(blob)
    raw = bytearray(base64.b64decode(c["ct"]))
    raw[0] ^= 0x01
    c["ct"] = base64.b64encode(bytes(raw)).decode()
    with pytest.raises(B.BackupError):
        B.decrypt_backup(json.dumps(c).encode("utf-8"), PASSPHRASE)


def test_no_passphrase_refuses_encryption(fast_kdf):
    with pytest.raises(B.BackupError):
        B.encrypt_backup({"a": 1}, "")


def test_blob_hides_all_plaintext_material(fast_kdf):
    """核心安全性質：容器入面唔可以搵到任何明文 secret / nonce / 憑證名。"""
    payload = db.export_backup()
    payload["credentials"] = [{"id": 1, "name": "openai-主力",
                               "enc_secret": "SUPERSECRETCIPHERTEXT",
                               "secret_nonce": "NONCE123456", "provider": "openai"}]
    text = B.encrypt_backup(payload, PASSPHRASE).decode("utf-8")
    for leak in ("SUPERSECRETCIPHERTEXT", "NONCE123456", "openai-主力"):
        assert leak not in text, f"加密容器洩漏咗明文：{leak}"


def test_container_metadata(fast_kdf):
    c = json.loads(B.encrypt_backup({"a": 1}, PASSPHRASE))
    assert c["v"] == B.CONTAINER_VERSION
    assert c["app"] == "keyrelay"
    assert c["alg"] == "AES-256-GCM"
    assert c["kdf"] == "argon2id"
    assert c["created_at"]
    assert {"salt", "nonce", "ct"} <= set(c)
    # 敏感嘢唔可以喺頂層明文出現
    assert "credentials" not in c


def test_filename_format():
    name = B.backup_filename()
    assert name.startswith("keyrelay-backup-") and name.endswith(B.FILE_EXT)


# ------------------------------------------------------------------ 設定狀態

def test_config_status_hides_secrets(webdav_cfg, monkeypatch):
    monkeypatch.setattr(config, "WEBDAV_USERNAME", "dav-user")
    monkeypatch.setattr(config, "WEBDAV_PASSWORD", "dav-pw")
    st = B.config_status()
    assert st["enabled"] and st["configured"]
    assert st["has_passphrase"] and st["has_username"] and st["has_password"]
    blob = json.dumps(st, ensure_ascii=False)
    for leak in (PASSPHRASE, "dav-pw", "dav-user"):
        assert leak not in blob, f"status 洩漏咗：{leak}"
    # url 淨留 origin——path 可能含 token / 用戶目錄
    assert st["url"] == "https://dav.example.com"


# ------------------------------------------------------------------ WebDAV 傳輸

def test_upload_mkcol_then_put(webdav_cfg):
    srv = FakeDav()
    res = B.upload_backup(b"payload", name="b1.krb", client=srv.client())
    assert res["name"] == "b1.krb" and res["size"] == 7
    assert srv.files["b1.krb"] == b"payload"
    assert srv.dir_created
    assert [m for m, _ in srv.calls].count("PUT") == 1


def test_upload_rejects_empty(webdav_cfg):
    with pytest.raises(B.BackupError):
        B.upload_backup(b"", client=FakeDav().client())


def test_upload_error_surfaces_http_status(webdav_cfg):
    class Fail(FakeDav):
        def handler(self, request):
            if request.method == "PUT":
                return httpx.Response(507)
            return super().handler(request)
    with pytest.raises(B.BackupError) as ei:
        B.upload_backup(b"x", name="b.krb", client=Fail().client())
    assert "507" in str(ei.value)


def test_list_remote_only_krb_sorted_desc(webdav_cfg):
    srv = FakeDav()
    srv.files = {
        "keyrelay-backup-20260101T010101Z.krb": b"a",
        "keyrelay-backup-20260103T010101Z.krb": b"b",
        "keyrelay-backup-20260102T010101Z.krb": b"c",
    }
    srv.extra = ["readme.txt", "secret.json"]
    out = B.list_remote(client=srv.client())
    assert [f["name"] for f in out] == [
        "keyrelay-backup-20260103T010101Z.krb",
        "keyrelay-backup-20260102T010101Z.krb",
        "keyrelay-backup-20260101T010101Z.krb",
    ]
    assert all(f["name"].endswith(B.FILE_EXT) for f in out)


def test_list_remote_404_is_empty(webdav_cfg):
    class NotFound(FakeDav):
        def handler(self, request):
            if request.method == "PROPFIND":
                return httpx.Response(404)
            return super().handler(request)
    assert B.list_remote(client=NotFound().client()) == []


def test_list_remote_requires_url(monkeypatch):
    monkeypatch.setattr(config, "WEBDAV_URL", "")
    with pytest.raises(B.BackupError):
        B.list_remote()


def test_download_and_delete(webdav_cfg):
    srv = FakeDav()
    srv.files = {"a.krb": b"data"}
    assert B.download_backup("a.krb", client=srv.client()) == b"data"
    assert B.delete_remote("a.krb", client=srv.client()) is True
    assert "a.krb" not in srv.files
    assert B.delete_remote("a.krb", client=srv.client()) is False      # 404 → False


@pytest.mark.parametrize("bad", ["../secret.krb", "sub/dir.krb", "evil.txt"])
def test_download_rejects_bad_names(webdav_cfg, bad):
    with pytest.raises(B.BackupError):
        B.download_backup(bad, client=FakeDav().client())


# ------------------------------------------------------------------ 編排

def test_run_backup_requires_enabled(monkeypatch, fast_kdf):
    monkeypatch.setattr(config, "WEBDAV_BACKUP_ENABLED", False)
    with pytest.raises(B.BackupError):
        B.run_backup()


def test_run_backup_requires_url_and_passphrase(monkeypatch, fast_kdf):
    monkeypatch.setattr(config, "WEBDAV_BACKUP_ENABLED", True)
    monkeypatch.setattr(config, "WEBDAV_URL", "")
    monkeypatch.setattr(config, "BACKUP_PASSPHRASE", "")
    with pytest.raises(B.BackupError):
        B.run_backup()


def test_run_backup_uploads_encrypted_snapshot(webdav_cfg, fast_kdf):
    srv = FakeDav()
    res = B.run_backup(client=srv.client())
    assert res["ok"] and res["size"] > 0
    assert res["name"] in srv.files
    remote = srv.files[res["name"]]
    # 遠端係加密容器：頂層冇 credentials，但用 passphrase 解得到
    assert "credentials" not in json.loads(remote)
    assert B.decrypt_backup(remote, PASSPHRASE) == db.export_backup()
    assert B.config_status()["last_result"]["ok"] is True


def test_prune_keeps_latest_n(webdav_cfg, fast_kdf, monkeypatch):
    monkeypatch.setattr(config, "WEBDAV_KEEP", 2)
    srv = FakeDav()
    srv.files = {
        "keyrelay-backup-20260101T010101Z.krb": b"old1",
        "keyrelay-backup-20260102T010101Z.krb": b"old2",
    }
    res = B.run_backup(client=srv.client())
    assert res["name"] in srv.files
    assert "keyrelay-backup-20260101T010101Z.krb" not in srv.files     # 最舊被 prune
    assert len(srv.files) == 2


def test_restore_requires_confirm(webdav_cfg, fast_kdf):
    with pytest.raises(B.BackupError):
        B.restore_from_remote("x.krb", client=FakeDav().client(), confirm=False)


def test_restore_requires_wellformed_payload(webdav_cfg, fast_kdf):
    srv = FakeDav()
    srv.files["bad.krb"] = B.encrypt_backup({"nope": 1}, PASSPHRASE)
    with pytest.raises(B.BackupError) as ei:
        B.restore_from_remote("bad.krb", client=srv.client(), confirm=True)
    assert "credentials" in str(ei.value)


# ------------------------------------------------------------------ 端點 / 授權

def test_status_endpoint_admin_only():
    with _client() as c:
        h = _setup_admin(c)
        assert c.get("/api/backup/webdav/status", headers=h).status_code == 200
        vh = _create_viewer(c, h)
        assert c.get("/api/backup/webdav/status", headers=vh).status_code == 403


def test_run_endpoint_requires_admin(webdav_cfg, fast_kdf):
    with _client() as c:
        h = _setup_admin(c)
        vh = _create_viewer(c, h)
        assert c.post("/api/backup/webdav/run", headers=vh).status_code == 403


def test_run_endpoint_400_when_disabled(monkeypatch, fast_kdf):
    monkeypatch.setattr(config, "WEBDAV_BACKUP_ENABLED", False)
    with _client() as c:
        h = _setup_admin(c)
        r = c.post("/api/backup/webdav/run", headers=h)
        assert r.status_code == 400
        assert "未啟用" in r.json()["detail"]


def test_list_endpoint_requires_url(monkeypatch):
    monkeypatch.setattr(config, "WEBDAV_URL", "")
    with _client() as c:
        h = _setup_admin(c)
        assert c.get("/api/backup/webdav/list", headers=h).status_code == 400


def test_restore_endpoint_requires_confirm(webdav_cfg, fast_kdf):
    with _client() as c:
        h = _setup_admin(c)
        r = c.post("/api/backup/webdav/restore", json={"name": "x.krb"}, headers=h)
        assert r.status_code == 400
        assert "confirm" in r.json()["detail"]


def test_full_roundtrip_backup_then_restore(webdav_cfg, fast_kdf):
    """end-to-end：建 cred → 備份 → 清空 → 還原 → 憑證返晒。"""
    with _client() as c:
        h = _setup_admin(c)
        _add_cred(c, h, name="openai-主力", provider="openai")
        _add_cred(c, h, name="claude-主力", provider="anthropic")

        srv = FakeDav()
        res = B.run_backup(client=srv.client())
        before = db.export_backup()
        assert len(before["credentials"]) == 2

        # 模擬災難：清空全部憑證
        db.import_backup({"meta": before["meta"], "credentials": []})
        assert db.export_backup()["credentials"] == []

        out = B.restore_from_remote(res["name"], client=srv.client(), confirm=True)
        assert out["restored_credentials"] == 2

        after = db.export_backup()
        assert sorted(x["name"] for x in after["credentials"]) == \
               sorted(x["name"] for x in before["credentials"])

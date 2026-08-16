"""Phase 2E Webhook（webhook:send / webhook:receive）測試。

覆蓋要點：
- admin 管理 subscriber：建 / 列 / 改 / 刪；invalid url（file:///gopher://）拒收
- 管理端點 admin-only：viewer / service token 一律 403
- **send**：向已註冊 subscriber 派送、附 HMAC 簽章、audit log（outbound/delivered）
- **send 失敗路徑**：停用 subscriber → 400；unreachable → 記 failed + failure_count+1
- **send 權限**：缺 webhook:send scope → 403；未知 subscriber → 404
- **receive**：入站事件記 inbound/received，source = integration；缺 scope → 403
- SSRF 安全：send 淨係去已註冊 subscriber，token 唔可以指定 arbitrary URL
"""
import threading

import pytest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from server import db
import server.main as _m

ORIGIN = _m.config.EXPECTED_ORIGIN

_RECEIVER = {}  # 本地接收端最後收到嘅 request（驗簽章用）


class _HookHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(n) if n else b""
        _RECEIVER["last"] = {
            "path": self.path,
            "body": body.decode("utf-8", "replace"),
            "sig": self.headers.get("X-KeyRelay-Signature"),
            "event": self.headers.get("X-KeyRelay-Event"),
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *a):
        pass


@pytest.fixture
def receiver():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _HookHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    _RECEIVER.clear()
    try:
        yield f"http://127.0.0.1:{port}/hook"
    finally:
        srv.shutdown()


def _setup(client):
    r = client.post("/api/setup", json={"password": "sup3rsecret", "confirm": "sup3rsecret"},
                    headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()


def _admin_headers(s):
    return {"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], "Origin": ORIGIN}


def _workbuddy_token(client, h):
    r = client.post("/api/service-tokens", json={"name": "wb", "integration": "workbuddy"}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _custom_token(client, h):
    r = client.post("/api/service-tokens", json={"name": "c", "integration": "custom"}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["token"]


# ---------------- admin 管理 subscriber ----------------

def test_admin_create_and_list_subscriber(client):
    h = _admin_headers(_setup(client))
    r = client.post("/api/webhooks",
                    json={"name": "WH", "url": "https://example.com/hook", "events": ["key_expired"]},
                    headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] and body["secret"] and len(body["secret"]) == 64
    assert body["url"] == "https://example.com/hook"
    assert "secret 只顯示一次" in body["warning"]
    lst = client.get("/api/webhooks", headers=h).json()["webhooks"]
    assert len(lst) == 1 and lst[0]["active"] is True


def test_invalid_url_rejected(client):
    h = _admin_headers(_setup(client))
    assert client.post("/api/webhooks", json={"name": "x", "url": "file:///etc/passwd"}, headers=h).status_code == 400
    assert client.post("/api/webhooks", json={"name": "x", "url": "gopher://x"}, headers=h).status_code == 400
    # 正常 http/https 過到
    assert client.post("/api/webhooks", json={"name": "x", "url": "http://127.0.0.1:9/h"}, headers=h).status_code == 200


def test_admin_only_manage(client):
    s = _setup(client)
    h = _admin_headers(s)
    client.post("/api/users", json={"username": "v", "password": "pw123456", "role": "viewer"}, headers=h)
    lg = client.post("/api/login", json={"username": "v", "password": "pw123456"}, headers={"Origin": ORIGIN})
    vh = {"X-Session-Token": lg.json()["session"], "Origin": ORIGIN}
    assert client.get("/api/webhooks", headers=vh).status_code == 403
    assert client.post("/api/webhooks", json={"name": "x", "url": "https://e/h"}, headers=vh).status_code == 403
    # service token 都唔可以管
    tok = _workbuddy_token(client, h)
    assert client.get("/api/webhooks", headers={"Authorization": f"Bearer {tok}"}).status_code in (401, 403)


def test_patch_and_delete_subscriber(client):
    h = _admin_headers(_setup(client))
    wid = client.post("/api/webhooks", json={"name": "WH", "url": "https://example.com/hook"}, headers=h).json()["id"]
    r = client.patch(f"/api/webhooks/{wid}", json={"active": False}, headers=h)
    assert r.status_code == 200 and r.json()["active"] is False
    assert client.delete(f"/api/webhooks/{wid}", headers=h).status_code == 200
    assert client.get(f"/api/webhooks/{wid}", headers=h).status_code == 404


# ---------------- send / receive ----------------

def test_send_delivers_and_logs(client, receiver):
    h = _admin_headers(_setup(client))
    wid = client.post("/api/webhooks", json={"name": "WH", "url": receiver}, headers=h).json()["id"]
    tok = _workbuddy_token(client, h)
    r = client.post("/api/webhook/send",
                    json={"subscriber_id": wid, "event": "ping", "payload": {"a": 1}},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["status"] == 200
    # 接收端收到 + 有 HMAC 簽章 + event header
    assert _RECEIVER["last"]["sig"].startswith("sha256=")
    assert _RECEIVER["last"]["event"] == "ping"
    # audit log：outbound / delivered
    evs = db.list_webhook_events()
    assert any(e["direction"] == "outbound" and e["status"] == "delivered" for e in evs)
    # subscriber 狀態更新
    sub = db.get_webhook_subscriber(wid)
    assert sub["last_delivered"] and sub["failure_count"] == 0


def test_send_to_inactive_fails(client, receiver):
    h = _admin_headers(_setup(client))
    wid = client.post("/api/webhooks", json={"name": "WH", "url": receiver}, headers=h).json()["id"]
    client.patch(f"/api/webhooks/{wid}", json={"active": False}, headers=h)
    tok = _workbuddy_token(client, h)
    r = client.post("/api/webhook/send", json={"subscriber_id": wid, "event": "x"},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 400


def test_send_unreachable_logs_failure(client):
    h = _admin_headers(_setup(client))
    wid = client.post("/api/webhooks", json={"name": "WH", "url": "http://127.0.0.1:1/dead"}, headers=h).json()["id"]
    tok = _workbuddy_token(client, h)
    r = client.post("/api/webhook/send", json={"subscriber_id": wid, "event": "x"},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert r.json()["ok"] is False
    sub = db.get_webhook_subscriber(wid)
    assert sub["failure_count"] >= 1
    evs = db.list_webhook_events()
    assert any(e["direction"] == "outbound" and e["status"] == "failed" for e in evs)


def test_send_requires_scope(client):
    h = _admin_headers(_setup(client))
    wid = client.post("/api/webhooks", json={"name": "WH", "url": "https://example.com/hook"}, headers=h).json()["id"]
    tok = _custom_token(client, h)  # custom 淨 health:read，冇 webhook:send
    r = client.post("/api/webhook/send", json={"subscriber_id": wid, "event": "x"},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_send_unknown_subscriber_404(client):
    h = _admin_headers(_setup(client))
    tok = _workbuddy_token(client, h)
    r = client.post("/api/webhook/send", json={"subscriber_id": 99999, "event": "x"},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 404


def test_receive_logs_inbound(client):
    h = _admin_headers(_setup(client))
    tok = _workbuddy_token(client, h)
    r = client.post("/api/webhook/receive",
                    json={"event": "deploy_done", "payload": {"rev": "abc"}},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "received"
    evs = db.list_webhook_events()
    assert any(e["direction"] == "inbound" and e["source"] == "workbuddy"
               and e["event"] == "deploy_done" for e in evs)


def test_receive_requires_scope(client):
    h = _admin_headers(_setup(client))
    tok = _custom_token(client, h)
    r = client.post("/api/webhook/receive", json={"event": "x"},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403

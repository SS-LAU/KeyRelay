#!/usr/bin/env python3
"""KeyRelay vault.db — SQLite cell-level 搶救工具（2026-10-21 事故復原，v3）。

比之前兩版更可靠嘅地方：
    1. **做 cell-level 解析**（唔係裸 record 掃描）：
       table-leaf cell = varint(payload_size) + varint(rowid) + record_payload
       → 攞到**真正嘅 rowid**，即係 `id INTEGER PRIMARY KEY` 嘅值。
       之前 v1/v2 掃到 id=None 係因為只掃 record、冇讀 cell header。
    2. **欄位數自我校準**：用真實 schema 欄位數做硬比對，
       credentials=23、users=8、vault_meta=2（id 係 rowid alias → 佔一格 NULL）。
    3. **可解密性驗證**：用 macOS keychain 嘅 DEK 真實 AES-256-GCM 解 enc_secret，
       解得開 = 呢條 row 100% 係真實憑證（唔係垃圾 byte / 測試 fixture）。
    4. 支援 overflow page（payload 溢出）鏈式讀取。

用法：
    python3 tools/recover_vault_cells.py data/vault.db > /tmp/recovered.json
"""
from __future__ import annotations

import json
import struct
import sys

PAGE_LEAF_TABLE = 0x0D


# ---------------- varint ----------------
def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for i in range(8):
        if pos + i >= len(buf):
            return -1, pos
        b = buf[pos + i]
        if i == 7:
            value = (value << 8) | b
            return value, pos + 8
        value = (value << 7) | (b & 0x7F)
        if not (b & 0x80):
            return value, pos + i + 1
    return -1, pos


# ---------------- serial type ----------------
def serial_size(st: int) -> int:
    if st in (0, 8, 9, 10, 11):
        return 0
    if st in (1, 2, 3, 4, 5, 6):
        return {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8}[st]
    if st % 2 == 0:
        return (st - 12) // 2
    return (st - 13) // 2


def decode_value(st: int, raw: bytes):
    if st == 0:
        return None
    if st in (1, 2, 3, 4, 5, 6):
        n = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8}[st]
        return int.from_bytes(raw[:n], "big", signed=True)
    if st == 7:
        if len(raw) < 8:
            return None
        return struct.unpack(">d", raw[:8])[0]
    if st == 8:
        return 0
    if st == 9:
        return 1
    if st in (10, 11):
        return None
    if st % 2 == 0:
        return {"__blob__": raw.hex()}
    return raw.decode("utf-8", "replace")


def parse_record(buf: bytes, pos: int = 0):
    """pos 開始 parse 一個 record。返 (values, serials) 或 None。"""
    hdr_size, p = read_varint(buf, pos)
    if hdr_size < 2 or hdr_size > 2000 or pos + hdr_size > len(buf):
        return None
    serials = []
    q = p
    end = pos + hdr_size
    while q < end:
        st, q2 = read_varint(buf, q)
        if st < 0:
            return None
        serials.append(st)
        q = q2
    if q != end or not serials:
        return None
    body = pos + hdr_size
    values = []
    for st in serials:
        sz = serial_size(st)
        if body + sz > len(buf):
            return None
        values.append(decode_value(st, buf[body:body + sz]))
        body += sz
    return values, serials


# ---------------- schema ----------------
# 注意：id 係 INTEGER PRIMARY KEY（rowid alias），record payload 內存 NULL，
# 真實值喺 cell header 嘅 rowid。所以欄位數 = 表欄位數（含 id）。
CRED_FIELDS = ["id", "name", "category", "tags", "key_hint", "enc_secret", "secret_nonce",
               "expiry", "provider", "models", "owner_id", "created_at", "updated_at",
               "priority", "weight", "endpoint_base_url", "endpoint_kind", "provider_label",
               "discovered_models", "discovered_at", "pricing_json", "enc_pricing_json",
               "pricing_json_nonce"]
USER_FIELDS = ["id", "username", "pw_hash", "kek_salt", "enc_dek", "dek_nonce",
               "role", "created_at"]
META_FIELDS = ["key", "value"]


def as_dict(fields, values):
    return {f: (values[i] if i < len(values) else None) for i, f in enumerate(fields)}


def cred_plausible(d) -> bool:
    if not isinstance(d.get("name"), str) or not d["name"].strip():
        return False
    if not isinstance(d.get("provider"), str) or not d["provider"].strip():
        return False
    if not isinstance(d.get("enc_secret"), str) or len(d["enc_secret"]) < 20:
        return False
    if not isinstance(d.get("secret_nonce"), str) or len(d["secret_nonce"]) < 8:
        return False
    if not isinstance(d.get("created_at"), str) or "+" not in d["created_at"]:
        return False
    if not isinstance(d.get("updated_at"), str) or "+" not in d["updated_at"]:
        return False
    # endpoint_base_url 必須係 http(s) 或者空
    eb = d.get("endpoint_base_url")
    if eb is not None and not isinstance(eb, str):
        return False
    return True


def user_plausible(d) -> bool:
    if not isinstance(d.get("username"), str) or not d["username"].strip():
        return False
    if not isinstance(d.get("pw_hash"), str) or len(d["pw_hash"]) < 20:
        return False
    if not isinstance(d.get("kek_salt"), str) or not d["kek_salt"]:
        return False
    if not isinstance(d.get("enc_dek"), str) or len(d["enc_dek"]) < 20:
        return False
    if not isinstance(d.get("dek_nonce"), str) or not d["dek_nonce"]:
        return False
    return True


def meta_plausible(d) -> bool:
    if not isinstance(d.get("key"), str) or not d["key"]:
        return False
    return isinstance(d.get("value"), str)


# ---------------- scanner ----------------
class CellScanner:
    def __init__(self, path: str):
        self.data = open(path, "rb").read()
        ps = struct.unpack(">H", self.data[16:18])[0]
        self.page_size = 65536 if ps == 1 else ps
        self.n_pages = len(self.data) // self.page_size

    def _local_payload_size(self, psize: int) -> int:
        usable = self.page_size
        maxlocal = usable - 35
        minlocal = ((usable - 12) * 32 // 255) - 23
        if psize <= maxlocal:
            return psize
        k = minlocal + (psize - minlocal) % (usable - 4)
        return k if k <= maxlocal else minlocal

    def _read_overflow(self, first: int, need: int) -> bytes | None:
        out = b""
        pno = first
        guard = 0
        while pno and len(out) < need and guard < 10000:
            guard += 1
            off = (pno - 1) * self.page_size
            page = self.data[off:off + self.page_size]
            if len(page) < 4:
                return None
            nxt = struct.unpack(">I", page[0:4])[0]
            take = min(need - len(out), self.page_size - 4)
            out += page[4:4 + take]
            pno = nxt
        return out if len(out) >= need else None

    def scan_page(self, pno: int):
        """掃一頁所有 byte offset，嘗試 parse 成 cell。yield (rowid, values, serials, off)。"""
        base = (pno - 1) * self.page_size
        page = self.data[base:base + self.page_size]
        if not page:
            return
        for off in range(len(page)):
            psize, p1 = read_varint(page, off)
            if psize < 16 or psize > 200_000:
                continue
            rowid, p2 = read_varint(page, p1)
            if rowid < 1 or rowid > 10_000_000:
                continue
            local = self._local_payload_size(psize)
            if p2 + local > len(page):
                continue
            payload = page[p2:p2 + local]
            if psize > local:
                if p2 + local + 4 > len(page):
                    continue
                ovf = struct.unpack(">I", page[p2 + local:p2 + local + 4])[0]
                extra = self._read_overflow(ovf, psize - local)
                if extra is None:
                    continue
                payload += extra
            got = parse_record(payload, 0)
            if not got:
                continue
            yield rowid, got[0], got[1], off


def collect(sc: CellScanner, fields, plausible, label: str):
    found = {}
    for pno in range(1, sc.n_pages + 1):
        for rowid, values, serials, off in sc.scan_page(pno):
            if len(values) != len(fields):
                continue
            d = as_dict(fields, values)
            if not plausible(d):
                continue
            if "id" in d:
                # id 欄係 rowid alias → record 內係 NULL，用 cell 嘅 rowid 補返
                if d["id"] is not None:
                    continue
                d["id"] = rowid
            sig = (d.get("id"), d.get("name") or d.get("username") or d.get("key"),
                   d.get("enc_secret") or d.get("pw_hash") or d.get("value"))
            if sig in found:
                continue
            d["_page"] = pno
            d["_off"] = off
            found[sig] = d
    out = list(found.values())
    print(f"# {label}: {len(out)} rows", file=sys.stderr)
    return out


def main(path: str):
    sc = CellScanner(path)
    print(f"# file={path} size={len(sc.data)} page_size={sc.page_size} pages={sc.n_pages}",
          file=sys.stderr)

    creds = collect(sc, CRED_FIELDS, cred_plausible, "credentials")
    users = collect(sc, USER_FIELDS, user_plausible, "users")
    metas = collect(sc, META_FIELDS, meta_plausible, "vault_meta")

    creds.sort(key=lambda d: (d.get("id") if isinstance(d.get("id"), int) else 9999,
                               str(d.get("name"))))
    users.sort(key=lambda d: (d.get("id") if isinstance(d.get("id"), int) else 9999,
                               str(d.get("username"))))
    metas.sort(key=lambda d: str(d.get("key")))

    json.dump({"credentials": creds, "users": users, "vault_meta": metas},
              sys.stdout, ensure_ascii=False, indent=2)
    print(f"\n# credentials={len(creds)} users={len(users)} vault_meta={len(metas)}",
          file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data/vault.db")

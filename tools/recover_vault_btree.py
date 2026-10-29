#!/usr/bin/env python3
"""KeyRelay vault.db — SQLite b-tree 級搶救工具（2026-10-21 事故復原，v2）。

比 tools/recover_vault_raw.py 更可靠嘅地方：
    1. 直接行 b-tree（root page + freelist leaf page），讀 cell pointer array，
       **攞到準確 rowid**（唔使靠 created_at / name 猜）。
    2. 唔靠「欄位數」猜 record 結構：改為用 table schema 嘅欄位數做嚴格比對，
       NULL（serial type 0）嘅欄位自然對應 rowid alias。
    3. 支援 overflow page（payload 溢出到其他 page）鏈式讀取。

原理：
    SQLite 嘅 DELETE 只係將 row 從 b-tree 摘走，**頁面內容未被覆寫**（除非 VACUUM
    或 secure_delete=ON）。freelist 內嘅 leaf page 仍然保留原本嘅 page header +
    cell pointer array + cell payload，所以行得返 b-tree 就攞得返完整 row。

用法：
    python3 tools/recover_vault_btree.py data/vault.db > /tmp/recovered_btree.json
"""
from __future__ import annotations

import json
import struct
import sys

PAGE_LEAF_TABLE = 0x0D
PAGE_INTERIOR_TABLE = 0x05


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


def parse_record_payload(buf: bytes):
    """buf = 完整 record（含 header）。返 values list 或 None。"""
    hdr_size, p = read_varint(buf, 0)
    if hdr_size < 2 or hdr_size > 2000 or hdr_size > len(buf):
        return None
    serials = []
    q = p
    end = hdr_size
    while q < end:
        st, q2 = read_varint(buf, q)
        if st < 0:
            return None
        serials.append(st)
        q = q2
    if q != end or not serials:
        return None
    body = hdr_size
    values = []
    for st in serials:
        sz = serial_size(st)
        if body + sz > len(buf):
            return None
        values.append(decode_value(st, buf[body:body + sz]))
        body += sz
    return values


class DB:
    def __init__(self, path: str):
        self.path = path
        self.data = open(path, "rb").read()
        ps = struct.unpack(">H", self.data[16:18])[0]
        self.page_size = 65536 if ps == 1 else ps
        self.n_pages = len(self.data) // self.page_size
        self.freelist_trunk = struct.unpack(">I", self.data[32:36])[0]
        self.freelist_count = struct.unpack(">I", self.data[36:40])[0]

    def page(self, pno: int) -> bytes:
        off = (pno - 1) * self.page_size
        return self.data[off:off + self.page_size]

    # ---------- b-tree ----------
    def page_header_offset(self, pno: int) -> int:
        return 100 if pno == 1 else 0

    def walk_btree(self, root: int):
        """行完整 b-tree，yield (rowid, payload_bytes, page_no, cell_offset)。"""
        stack = [root]
        seen = set()
        while stack:
            pno = stack.pop()
            if pno in seen or pno < 1 or pno > self.n_pages:
                continue
            seen.add(pno)
            page = self.page(pno)
            h = self.page_header_offset(pno)
            if h + 8 > len(page):
                continue
            ptype = page[h]
            ncell = struct.unpack(">H", page[h + 3:h + 5])[0]
            if ptype == PAGE_INTERIOR_TABLE:
                cellptr_base = h + 12
                for i in range(ncell):
                    cp = cellptr_base + 2 * i
                    if cp + 2 > len(page):
                        break
                    child = struct.unpack(">I", page[cp:cp + 4])[0]
                    stack.append(child)
                right = struct.unpack(">I", page[h + 8:h + 12])[0]
                if right:
                    stack.append(right)
            elif ptype == PAGE_LEAF_TABLE:
                cellptr_base = h + 8
                for i in range(ncell):
                    cp = cellptr_base + 2 * i
                    if cp + 2 > len(page):
                        break
                    off = struct.unpack(">H", page[cp:cp + 2])[0]
                    got = self.read_cell(page, off, pno)
                    if got:
                        yield got

    def read_cell(self, page: bytes, off: int, pno: int):
        """讀 table leaf cell：varint payload_size, varint rowid, payload, [overflow]。"""
        if off <= 0 or off >= len(page):
            return None
        psize, p = read_varint(page, off)
        if psize < 0 or psize > 100_000_000:
            return None
        rowid, p2 = read_varint(page, p)
        if rowid < 0:
            return None
        # usable size（page 內真正可用 bytes）
        local = self._local_payload_size(psize)
        payload = page[p2:p2 + local]
        if len(payload) < local:
            return None
        if psize > local:
            ovf = struct.unpack(">I", page[p2 + local:p2 + local + 4])[0]
            extra = self._read_overflow(ovf, psize - local)
            if extra is None:
                return None
            payload += extra
        return (rowid, bytes(payload), pno, off)

    def _local_payload_size(self, psize: int) -> int:
        """SQLite 公式：min-local = (usable-12)*32/255 - 23; local = min(psize, min-local+23)"""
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
            page = self.page(pno)
            if len(page) < 4:
                return None
            nxt = struct.unpack(">I", page[0:4])[0]
            take = min(need - len(out), self.page_size - 4)
            out += page[4:4 + take]
            pno = nxt
        return out if len(out) >= need else None

    # ---------- freelist ----------
    def freelist_leaf_pages(self):
        """行 freelist trunk chain，yield 所有被釋放嘅 page number。"""
        out = []
        trunk = self.freelist_trunk
        guard = 0
        while trunk and guard < 100000:
            guard += 1
            page = self.page(trunk)
            if len(page) < 8:
                break
            nxt = struct.unpack(">I", page[0:4])[0]
            nleaf = struct.unpack(">I", page[4:8])[0]
            for i in range(min(nleaf, (self.page_size - 8) // 4)):
                p = 8 + 4 * i
                if p + 4 > len(page):
                    break
                out.append(struct.unpack(">I", page[p:p + 4])[0])
            trunk = nxt
        return out

    def freelist_trunk_pages(self):
        out = []
        trunk = self.freelist_trunk
        guard = 0
        while trunk and guard < 100000:
            guard += 1
            out.append(trunk)
            page = self.page(trunk)
            if len(page) < 8:
                break
            trunk = struct.unpack(">I", page[0:4])[0]
        return out


# ---------------- schema ----------------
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
    if not isinstance(d.get("name"), str) or not d["name"]:
        return False
    if not isinstance(d.get("provider"), str) or not d["provider"]:
        return False
    if not isinstance(d.get("enc_secret"), str) or len(d["enc_secret"]) < 20:
        return False
    if not isinstance(d.get("secret_nonce"), str) or len(d["secret_nonce"]) < 8:
        return False
    if not isinstance(d.get("created_at"), str) or "+" not in d["created_at"]:
        return False
    if not isinstance(d.get("updated_at"), str) or "+" not in d["updated_at"]:
        return False
    return True


def user_plausible(d) -> bool:
    if not isinstance(d.get("username"), str) or not d["username"]:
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
    return isinstance(d.get("key"), str) and bool(d["key"]) and isinstance(d.get("value"), str)


def collect(db: DB, root: int, fields, plausible, label: str):
    """行 b-tree + freelist，收所有 plausible row。"""
    found = {}

    def add(rowid, payload, origin):
        values = parse_record_payload(payload)
        if values is None or len(values) != len(fields):
            return
        d = as_dict(fields, values)
        if not plausible(d):
            return
        # id 欄位對 rowid alias：record 入面係 NULL，用 b-tree rowid 補返
        if "id" in d and d["id"] is None:
            d["id"] = rowid
        sig = (d.get("id"), d.get("name") or d.get("username") or d.get("key"),
               d.get("enc_secret") or d.get("pw_hash") or d.get("value"))
        if sig in found:
            return
        d["_origin"] = origin
        found[sig] = d

    for rowid, payload, pno, off in db.walk_btree(root):
        add(rowid, payload, f"btree p{pno}@{off}")

    # freelist 內嘅 leaf page：page header 仍然係 table-leaf type，可以再行一次
    trunk_pages = set(db.freelist_trunk_pages())
    for pno in db.freelist_leaf_pages():
        if pno in trunk_pages:
            continue
        page = db.page(pno)
        if not page:
            continue
        ptype = page[0]
        if ptype != PAGE_LEAF_TABLE:
            continue
        ncell = struct.unpack(">H", page[3:5])[0]
        if ncell == 0 or ncell > 5000:
            continue
        for i in range(ncell):
            cp = 8 + 2 * i
            if cp + 2 > len(page):
                break
            off = struct.unpack(">H", page[cp:cp + 2])[0]
            got = db.read_cell(page, off, pno)
            if got:
                add(got[0], got[1], f"freelist p{pno}@{off}")

    out = list(found.values())
    print(f"# {label}: {len(out)} rows", file=sys.stderr)
    return out


def main(path: str):
    db = DB(path)
    print(f"# file={path} size={len(db.data)} page_size={db.page_size} "
          f"pages={db.n_pages} freelist={db.freelist_count}", file=sys.stderr)

    creds = collect(db, 4, CRED_FIELDS, cred_plausible, "credentials")
    users = collect(db, 6, USER_FIELDS, user_plausible, "users")
    metas = collect(db, 2, META_FIELDS, meta_plausible, "vault_meta")

    creds.sort(key=lambda d: (d.get("id") if isinstance(d.get("id"), int) else 999,
                               str(d.get("name"))))
    users.sort(key=lambda d: (d.get("id") if isinstance(d.get("id"), int) else 999,
                               str(d.get("username"))))
    metas.sort(key=lambda d: str(d.get("key")))

    json.dump({"credentials": creds, "users": users, "vault_meta": metas},
              sys.stdout, ensure_ascii=False, indent=2)
    print(f"\n# credentials={len(creds)} users={len(users)} vault_meta={len(metas)}",
          file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data/vault.db")

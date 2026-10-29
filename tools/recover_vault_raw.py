#!/usr/bin/env python3
"""KeyRelay vault.db — SQLite record-level 搶救工具（2026-10-21 事故復原）。

事故背景：
    測試用 `importlib.reload(config)` 令 `config.DB_PATH` 由臨時路徑重置返真實
    `data/vault.db`，之後 conftest 嘅 clean_state() 對真實 DB 做咗
    `DELETE FROM credentials / users / vault_meta / events ...`。
    SQLite 嘅 DELETE 只係將 row 從 b-tree 摘走，**頁面內容並未被覆寫**
    （除非 VACUUM / secure_delete）。所以 raw 檔案入面仲留住完整嘅
    record payload（enc_secret、secret_nonce、pw_hash、enc_dek…全部都在）。

本工具：
    1. 逐 page 掃描所有 byte offset，嘗試 parse 成 SQLite record（header + serial types）
    2. 依「欄位數 + 型別 + 內容合理性」篩選候選 row
    3. 輸出 JSON（每個 table 一個 list），可以揀返要 restore 嘅 row 出嚟重建

用法：
    python3 tools/recover_vault_raw.py data/vault.db > /tmp/recovered.json
"""
from __future__ import annotations

import json
import sys


def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """讀 SQLite varint（最多 9 bytes）。返 (value, new_pos)。"""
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


def serial_size(st: int) -> int:
    if st == 0 or st in (8, 9):
        return 0
    if st in (1, 2, 3, 4, 5, 6):
        return {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8}[st]
    if st in (10, 11):
        return 0
    if st % 2 == 0:
        return (st - 12) // 2
    return (st - 13) // 2


def decode_value(st: int, raw: bytes):
    if st == 0:
        return None
    if st in (1, 2, 3, 4, 5, 6):
        n = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8}[st]
        v = int.from_bytes(raw[:n], "big", signed=True)
        return v
    if st == 7:
        import struct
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


def parse_record(buf: bytes, pos: int):
    """嘗試喺 pos 開始 parse 一個 SQLite record。返 (values, serials) 或 None。"""
    hdr_size, p = read_varint(buf, pos)
    if hdr_size < 2 or hdr_size > 400 or pos + hdr_size > len(buf):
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


# ---------------- schema（由 server/db.py 定義）----------------
# 注意：`id INTEGER PRIMARY KEY` 係 rowid alias → **唔會存喺 record payload 入面**。
# 所以 payload 欄位數 = 表欄位數 - 1（id 除外）。id 要由 cell header 嘅 rowid 讀，
# 但 raw byte scan 冇 cell context → 用 created_at / name 對應返。
CRED_FIELDS = ["name", "category", "tags", "key_hint", "enc_secret", "secret_nonce",
               "expiry", "provider", "models", "owner_id", "created_at", "updated_at",
               "priority", "weight", "endpoint_base_url", "endpoint_kind", "provider_label",
               "discovered_models", "discovered_at", "pricing_json", "enc_pricing_json",
               "pricing_json_nonce"]
USER_FIELDS = ["username", "pw_hash", "kek_salt", "enc_dek", "dek_nonce", "role",
               "created_at"]
META_FIELDS = ["key", "value"]


def as_dict(fields, values):
    d = {}
    for i, f in enumerate(fields):
        d[f] = values[i] if i < len(values) else None
    return d


def cred_plausible(d) -> bool:
    if not isinstance(d.get("name"), str) or not d["name"]:
        return False
    if not isinstance(d.get("provider"), str):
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


def main(path: str):
    data = open(path, "rb").read()
    page_size = int.from_bytes(data[16:18], "big") or 4096
    page_count = len(data) // page_size
    print(f"# file={path} size={len(data)} page_size={page_size} pages={page_count}",
          file=sys.stderr)

    creds, users, metas = [], [], []
    seen_cred, seen_user, seen_meta = set(), set(), set()

    for pno in range(page_count):
        page = data[pno * page_size:(pno + 1) * page_size]
        for off in range(len(page)):
            got = parse_record(page, off)
            if not got:
                continue
            values, serials = got
            n = len(values)
            if n == len(CRED_FIELDS):
                d = as_dict(CRED_FIELDS, values)
                if cred_plausible(d):
                    sig = (d["name"], d["enc_secret"], d["created_at"])
                    if sig not in seen_cred:
                        seen_cred.add(sig)
                        d["_page"] = pno
                        d["_offset"] = off
                        creds.append(d)
            elif n == len(USER_FIELDS):
                d = as_dict(USER_FIELDS, values)
                if user_plausible(d):
                    sig = (d["username"], d["pw_hash"])
                    if sig not in seen_user:
                        seen_user.add(sig)
                        d["_page"] = pno
                        d["_offset"] = off
                        users.append(d)
            elif n == len(META_FIELDS):
                d = as_dict(META_FIELDS, values)
                if meta_plausible(d):
                    sig = (d["key"], d["value"])
                    if sig not in seen_meta:
                        seen_meta.add(sig)
                        d["_page"] = pno
                        d["_offset"] = off
                        metas.append(d)

    creds.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("name") or "")))
    users.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("username") or "")))
    out = {"credentials": creds, "users": users, "vault_meta": metas}
    json.dump(out, sys.stdout, ensure_ascii=False, indent=2)
    print(f"\n# credentials={len(creds)} users={len(users)} vault_meta={len(metas)}",
          file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data/vault.db")

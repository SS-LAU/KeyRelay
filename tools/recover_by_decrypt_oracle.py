#!/usr/bin/env python3
"""KeyRelay vault.db — 「解密 oracle」搶救（2026-10-21 事故復原，v4）。

核心思路
    唔再靠猜欄位數 / 靠 plausibility 過濾。而係：
    **用 macOS keychain 嘅 DEK 做真值 oracle** —— 任何一組 (nonce, ct) 能夠
    AES-256-GCM 解得開，就 100% 係真實憑證資料（垃圾 byte 幾乎唔可能撞中）。

做法
    1. 逐 page、逐 byte offset 掃描所有可能嘅 record（header + serial types + body）。
    2. 對每個候選 record 嘅**所有欄位組合**，試「相鄰兩欄 (text, text) 當 (nonce, ct)」
       用 DEK 解；解得開即刻標記。
    3. 輸出解得開嘅 (欄位索引對, 明文) —— 從明文長度/前綴可以對應返
       credentials.enc_secret 或 users.enc_dek。
    4. 再由「已確認 record」推導出完整欄位對齊，然後抽出所有同結構 record。

用法：
    python3 tools/recover_by_decrypt_oracle.py data/vault.db
"""
from __future__ import annotations

import base64
import json
import struct
import subprocess
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def load_dek() -> bytes:
    out = subprocess.run(
        ["security", "find-generic-password", "-s", "com.keyrelay.dek",
         "-a", "vault-auto-unseal-dek", "-w"],
        capture_output=True, text=True, check=True).stdout.strip()
    return base64.b64decode(out)


def load_kek() -> bytes:
    out = subprocess.run(
        ["security", "find-generic-password", "-s", "com.keyrelay.kek",
         "-a", "vault-auto-unseal", "-w"],
        capture_output=True, text=True, check=True).stdout.strip()
    return base64.b64decode(out)


# ---------------- varint / serial type ----------------
def read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for i in range(8):
        if pos + i >= len(buf):
            return -1, pos
        b = buf[pos + i]
        if i == 7:
            return (value << 8) | b, pos + 8
        value = (value << 7) | (b & 0x7F)
        if not (b & 0x80):
            return value, pos + i + 1
    return -1, pos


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
        return struct.unpack(">d", raw[:8])[0] if len(raw) >= 8 else None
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


def is_b64(s) -> bool:
    if not isinstance(s, str) or len(s) < 16:
        return False
    try:
        base64.b64decode(s, validate=True)
        return True
    except Exception:
        return False


def main(path: str):
    dek = load_dek()
    kek = load_kek()
    aesgcm = AESGCM(dek)
    aesgcm_kek = AESGCM(kek)

    data = open(path, "rb").read()
    ps = struct.unpack(">H", data[16:18])[0]
    ps = 65536 if ps == 1 else ps
    n_pages = len(data) // ps
    print(f"# file={path} pages={n_pages} page_size={ps}", file=sys.stderr)

    hits = []          # (page, off, nfields, idx_nonce, idx_ct, plain, which)
    seen = set()
    for pno in range(1, n_pages + 1):
        page = data[(pno - 1) * ps:pno * ps]
        for off in range(len(page)):
            got = parse_record(page, off)
            if not got:
                continue
            values, serials = got
            n = len(values)
            if n < 3 or n > 30:
                continue
            for i in range(n - 1):
                a, b = values[i], values[i + 1]
                if not is_b64(a) or not is_b64(b):
                    continue
                try:
                    pt = aesgcm.decrypt(base64.b64decode(a), base64.b64decode(b), None)
                except Exception:
                    continue
                sig = (n, i, pt[:32])
                if sig in seen:
                    continue
                seen.add(sig)
                hits.append({"page": pno, "off": off, "nfields": n,
                             "idx_nonce": i, "idx_ct": i + 1,
                             "plain_len": len(pt),
                             "plain_preview": pt[:48].decode("utf-8", "replace"),
                             "plain_b64": base64.b64encode(pt).decode()})
                print(f"# HIT page={pno} off={off} nfields={n} idx={i}/{i+1} "
                      f"len={len(pt)} preview={pt[:48]!r}", file=sys.stderr)
    json.dump(hits, sys.stdout, ensure_ascii=False, indent=2)
    print(f"\n# total hits={len(hits)}", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data/vault.db")

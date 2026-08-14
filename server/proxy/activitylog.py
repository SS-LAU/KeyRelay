"""KeyRelay 結構化活動日誌（Milestone B5）。

安全不變式（開發守則 #4）：log 只記 metadata，絕不記
  secret / prompt / response / completion / messages / content。
formatter 層（_sanitize）強制屏蔽 forbidden 欄位，即使 caller 誤傳都唔會落 log——
呢個係 security boundary，唔靠 caller 自律。

設計要點：
- 只收 metadata：event / key_id / provider / model / policy / attempt / status /
  action / category / request_id。全部非敏感。
- 唔收：key.secret、incoming request body（含 prompt）、upstream response body /
  content、raw headers。
- defense-in-depth：除咗禁 key 名，仲 scan string value 嘅常見 secret 形態
  （sk-... / sk-ant-... / Bearer ... / x-api-key: ...），一旦命中即 redact。
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Optional

# 日誌開關：env KEYRELAY_LOG_LEVEL 控制（off/none/false/0/空 → 完全靜音；
# info/debug/warning → 經 stderr 輸出）。預設 warning 等同舊有靜音行為（.info 被 level 擋）。
logger = logging.getLogger("keyrelay.activity")
_LEVEL = os.environ.get("KEYRELAY_LOG_LEVEL", "warning").strip().lower()
if _LEVEL in ("off", "none", "false", "0", ""):
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    logger.propagate = False
else:
    _lvl = getattr(logging, _LEVEL.upper(), logging.WARNING)
    logger.setLevel(_lvl)
    if not logger.handlers:
        _h = logging.StreamHandler()
        _h.setLevel(_lvl)
        _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(_h)
    logger.propagate = False


# ---------------- formatter 層：強制屏蔽（security boundary）----------------
# 絕對唔可以落 log 嘅欄位名（case-insensitive）。注意 key_id / key_name 唔喺此列，
# 因為 id/name 係非敏感 metadata；真正嘅 secret 欄位名（secret / api_key）先禁。
_FORBIDDEN_KEYS = frozenset({
    "secret", "api_key", "apikey", "token", "password", "passwd",
    "prompt", "response", "completion", "messages", "content", "text",
    "body", "headers", "raw", "input", "output", "system",
})

# 常見 secret 形態（string value scanning，defense-in-depth）
_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{10,}"),
    re.compile(r"x-api-key[:=]\s*[A-Za-z0-9._-]{10,}"),
]


def _is_forbidden_key(k: str) -> bool:
    return k.lower() in _FORBIDDEN_KEYS


def _scan_value(v: Any) -> bool:
    """defense-in-depth：掃描 value 有無 secret 形態（recursive）。"""
    if isinstance(v, str):
        return any(p.search(v) for p in _SECRET_PATTERNS)
    if isinstance(v, dict):
        return any(_is_forbidden_key(k) or _scan_value(val) for k, val in v.items())
    if isinstance(v, (list, tuple, set)):
        return any(_scan_value(x) for x in v)
    return False


def _sanitize(fields: dict) -> dict:
    """formatter 層強制：剔除 forbidden key，掃描 value；唔會 raise（唔可以令 request path 崩）。"""
    clean: dict = {}
    for k, v in fields.items():
        if _is_forbidden_key(k):
            # 留 marker 證明有嘗試記（方便審計發現 caller bug），但唔記原值
            clean[k] = "<redacted:forbidden-key>"
            continue
        if _scan_value(v):
            clean[k] = "<redacted:secret-pattern>"
            continue
        clean[k] = v
    return clean


class ActivityLog:
    """結構化活動日誌。同步寫入 python logging（下游可 ingest）+ 可選 in-memory capture（測試用）。"""

    def __init__(self, logger: Optional[logging.Logger] = None):
        self._logger = logger or logging.getLogger("keyrelay.activity")
        self._capture: Optional[list] = None

    def enable_capture(self) -> list:
        """開啟 in-memory capture，返回 share 嘅 list（測試用）。"""
        self._capture = []
        return self._capture

    def disable_capture(self):
        self._capture = None

    def record(self, event: str, **fields):
        fields = dict(fields)
        fields["event"] = event
        fields["ts"] = round(time.time(), 3)
        clean = _sanitize(fields)
        self._logger.info("KEYRELAY %s", clean)
        if self._capture is not None:
            self._capture.append(clean)
        return clean

    def records(self) -> list:
        return list(self._capture or [])


# module-level 單例：engine 用呢個，caller 唔使自己 new
activity = ActivityLog()

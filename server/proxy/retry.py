"""RetryController — per-request retry budget（B2）。

職責（嚴格限定，唔越界）：
- 只持 **request-local** state：request_id / attempt / max_attempts / stream_started。
- 決定「呢次 request 仲可唔可以再試」（can_attempt）同「退避幾耐」（backoff）。
- **唔做** key selection（嗰係 KeyPool.select 嘅嘢）、**唔知** round-robin 點實作、
  **唔解析** provider 回應、亦**唔更新** key state（嗰係 engine 經 KeyPool 做）。

邊界守死：Key state（global, shared）≠ Request retry state（local）。
RetryController 嘅 attempt 唔可以寫落 Key 物件度（見 keypool.Key 註解）。
"""
from __future__ import annotations

import random

from .. import config


class RetryController:
    def __init__(self, request_id: str, max_attempts: int | None = None):
        self.request_id = request_id
        self.max_attempts = max_attempts or config.PROXY_MAX_ATTEMPTS
        self.attempt = 0                 # 已試次數（local）
        self.stream_started = False      # SSE 是否已發出第一個 data chunk（B2/B4 boundary）
        self.last_action = None          # 最後一次 classify 結果，方便 log

    def can_attempt(self) -> bool:
        """仲有 budget 先可以再試。呢個係防止 retry storm 嘅唯一硬閘（per-request）。"""
        return self.attempt < self.max_attempts

    def register_attempt(self):
        self.attempt += 1

    def mark_stream_started(self):
        self.stream_started = True

    def backoff(self) -> float:
        """指數退避 + jitter。config.PROXY_RETRY_BACKOFF_BASE==0 時直接 0（測試用）。"""
        if config.PROXY_RETRY_BACKOFF_BASE <= 0:
            return 0.0
        exp = config.PROXY_RETRY_BACKOFF_BASE * (2 ** min(self.attempt, 6))
        exp = min(exp, config.PROXY_RETRY_BACKOFF_MAX)
        return exp * random.uniform(0.5, 1.0)

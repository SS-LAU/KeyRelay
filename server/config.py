"""KeyRelay 鑰驛 — 全域設定（無外部依賴）。"""
import json
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(BASE_DIR)            # keyrelay/
STATIC_DIR = os.path.join(PROJECT_DIR, "static")
DATA_DIR = os.environ.get("KEYRELAY_DATA_DIR", os.path.join(PROJECT_DIR, "data"))
DB_PATH = os.environ.get("KEYRELAY_DB_PATH", os.path.join(DATA_DIR, "vault.db"))

# 只聽本機 loopback，永唔對外
HOST = "127.0.0.1"
PORT = 18317
EXPECTED_ORIGIN = f"http://{HOST}:{PORT}"

# 日誌開關：env KEYRELAY_LOG_LEVEL 控制。off/none → 完全靜音；info/debug/warning → stderr 輸出
LOG_LEVEL = os.environ.get("KEYRELAY_LOG_LEVEL", "warning").strip().lower()

# 閒置自鎖
IDLE_TIMEOUT = 15 * 60  # 秒

# Proxy（KeyRelay）上游 base url，可被環境變數覆寫（測試用 mock）
OPENAI_BASE_URL = os.environ.get("KEYVAULT_OPENAI_URL", "https://api.openai.com/v1")
ANTHROPIC_BASE_URL = os.environ.get("KEYVAULT_ANTHROPIC_URL", "https://api.anthropic.com")
PROXY_TIMEOUT = 30.0

# Proxy retry / failover（B2）
PROXY_MAX_ATTEMPTS = 3                       # per-request retry budget（唔係全局 counter）
PROXY_RETRY_BACKOFF_BASE = 0.1              # s，指數退避 base；設 0 可停用（測試用）
PROXY_RETRY_BACKOFF_MAX = 2.0               # s，退避上限
# Per-request 總體 deadline（橫跨所有 attempts + backoff）。
# 預設 60s ＝ PROXY_TIMEOUT=30s × 2，即係「容許兩次 full attempt」。
# 點解由 35s 上調（2026-09-07）：實戰 upstream（自訂 gateway）latency 實測 4.7–14.1s，
# 35s 之下「第一次 attempt 食 30s timeout」就只剩 5s → 第二次 failover 未跑完就被 cut → 504，
# 明明 retry 可以救返。60s 保住 2 次 full attempt，同時仍然遠低於 30×3=90s 災難。
# 設 0 或負數 = 停用 deadline 檢查（用 PROXY_MAX_ATTEMPTS 自然停）。
PROXY_TOTAL_DEADLINE = float(os.environ.get("KEYRELAY_PROXY_TOTAL_DEADLINE", "60"))
PROXY_DEFAULT_COOLDOWN = 60.0               # s，upstream 無 Retry-After 時用（全局 fallback）
# 各 provider 預設 cooldown（upstream 無 Retry-After 時用）；可日後按 provider 調整
COOLDOWN_BY_PROVIDER = {"openai": 60.0, "anthropic": 90.0}
PROXY_SELECTION_POLICY = "round_robin"      # B1 策略；日後可 config 化

# ---- Per-upstream-host timeout override（慢 gateway 專用）-------------------
# 背景（2026-10-21 實測）：hcnsec（new-api gateway）會派到慢 model——
#   glm-5.3-flash 上游實測 37.9s、glm-5.3 51.1s，遠超全域 PROXY_TIMEOUT=30s
#   → 每次都 504（上游根本冇死，係我哋 cut 得太早）。
# 慢 gateway 需要更長嘅 per-attempt 預算 + request deadline；
# 其餘 provider 一律沿用全域 30s / 60s（唔拖慢全部）。
#
# 格式：{"<hostname>": {"attempt": 秒, "deadline": 秒}}
#   hostname  = key.endpoint_base_url 嘅 hostname（小寫），例如 "api.hcnsec.cn"
#   attempt   = 該 host 每次 upstream attempt 嘅 timeout 上限
#   deadline  = 該 host 嘅 per-request 總 deadline（橫跨 attempts + backoff）
#
# 不變式（per-host 版，同全域版同一 spirit）：
#   deadline >= attempt × 2      → 保住兩次 full attempt（failover 唔會被 cut）
#   deadline <  attempt × MAX_ATTEMPTS → 保住「消除級聯 hang」嘅初衷
#
# env 覆寫：KEYRELAY_TIMEOUT_BY_HOST='{"api.hcnsec.cn": {"attempt": 90, "deadline": 180}}'
_DEFAULT_TIMEOUT_BY_HOST = {
    "api.hcnsec.cn": {"attempt": 70.0, "deadline": 140.0},
}
TIMEOUT_BY_HOST = dict(_DEFAULT_TIMEOUT_BY_HOST)
_raw_timeout_by_host = os.environ.get("KEYRELAY_TIMEOUT_BY_HOST", "").strip()
if _raw_timeout_by_host:
    try:
        _parsed = json.loads(_raw_timeout_by_host)
        if isinstance(_parsed, dict):
            TIMEOUT_BY_HOST.update(_parsed)
    except Exception:
        # 壞 JSON 唔應該令個 server 起唔到：用預設值，繼續行
        pass

# 排程健康檢查（Phase 2：30s 主動探活，早期發現 dead key）
HEALTH_CHECK_ENABLED = os.environ.get("KEYRELAY_HEALTH_CHECK_ENABLED", "1") != "0"
HEALTH_CHECK_INTERVAL = float(os.environ.get("KEYRELAY_HEALTH_CHECK_INTERVAL", "15"))
# provider → 探活 base url。得 openai / anthropic 有乾淨 chat endpoint + 固定 base。
# google（generateContent 要 model param，易 false 400）/ custom（無固定 endpoint）跳過。
HEALTH_CHECK_BASE_URLS = {
    "openai": OPENAI_BASE_URL,
    "anthropic": ANTHROPIC_BASE_URL,
}

# 自動掃描（Phase 2.5：定時刷新 agent 連接狀態 + best-effort 發現模型）
AGENT_SCAN_ENABLED = os.environ.get("KEYRELAY_AGENT_SCAN_ENABLED", "1") != "0"
AGENT_SCAN_INTERVAL = float(os.environ.get("KEYRELAY_AGENT_SCAN_INTERVAL", "60"))

# Argon2id 參數（OWASP 參考值）
ARGON_TIME_COST = 3
ARGON_MEM_COST = 64 * 1024   # KiB → 64 MiB
ARGON_PARALLELISM = 4
ARGON_HASH_LEN = 32
ARGON_SALT_LEN = 16

os.makedirs(DATA_DIR, exist_ok=True)

# Phase 3.2：metrics snapshot 排程（每小時 persist in-memory metrics；disable=0 可關）
METRIC_SNAPSHOT_INTERVAL = float(os.environ.get("KEYRELAY_METRIC_SNAPSHOT_INTERVAL", "3600"))
METRIC_SNAPSHOT_ENABLED = os.environ.get("KEYRELAY_METRIC_SNAPSHOT_ENABLED", "1") != "0"

# Upstream TLS verification（SECURITY.md T7）：同一個 flag 控制所有上游 httpx client
#   True  → 驗證 upstream TLS certificate（default，防止 MITM）
#   False → 跳過驗證（僅用於 local mock / 自簽 cert 測試環境）
VERIFY_UPSTREAM_TLS = os.environ.get("KEYRELAY_VERIFY_UPSTREAM_TLS", "1") != "0"

# Phase 5：自動簽到（心跳/存活檢測）
#   CHECKIN_ENABLED  → 啟用/關閉 check-in 週期探活（預設開啟）
#   CHECKIN_INTERVAL → check-in 間隔（秒），預設 300s（5 分鐘），較健康檢查寬鬆
#   KEY_CHECKIN_THRESHOLD → 連續 Miss N 次 check-in 才標 stale/offline，避免單次網絡抖動誤判
CHECKIN_ENABLED = os.environ.get("KEYRELAY_CHECKIN_ENABLED", "1") != "0"
CHECKIN_INTERVAL = float(os.environ.get("KEYRELAY_CHECKIN_INTERVAL", "300"))
KEY_CHECKIN_THRESHOLD = int(os.environ.get("KEYRELAY_CHECKIN_THRESHOLD", "3"))

# Phase 6：警報系統
#   NOTIFY_ENABLED  --- 啟用/關閉警報系統（預設 1）
#   NOTIFY_WEBHOOK  --- Webhook URL（當 key 狀態變更時 POST 通知）
#   NOTIFY_EMAIL    --- 郵件收件人（未來實裝）
#   NOTIFY_CHANNELS --- 啟用的通知通道，逗號分隔：webhook,email
NOTIFY_ENABLED = os.environ.get("KEYRELAY_NOTIFY_ENABLED", "1") != "0"
NOTIFY_WEBHOOK = os.environ.get("KEYRELAY_NOTIFY_WEBHOOK", "")
NOTIFY_EMAIL = os.environ.get("KEYRELAY_NOTIFY_EMAIL", "")
NOTIFY_CHANNELS = os.environ.get("KEYRELAY_NOTIFY_CHANNELS", "webhook")

# B4 · WebDAV 加密備份（默認關、用家自配；PRD：唔做雲端同步，要用家自己配）
#   WEBDAV_BACKUP_ENABLED    → 總開關，默認 0（關）
#   WEBDAV_URL/USERNAME/PASSWORD → 用家自己嘅 WebDAV 伺服器（例如 Nextcloud / Synology）
#   BACKUP_PASSPHRASE        → **必須**：第二層加密嘅 passphrase
#   WEBDAV_BACKUP_SCHEDULED  → 定時自動備份（默認 0；要配 ENABLED=1 先有效）
#   WEBDAV_KEEP              → 遠端保留幾多份舊備份（0 = 唔清理）
#
# 安全底線：export_backup() 內含 enc_dek + salt，若無第二層加密，
# 放落第三方 WebDAV 等於將「加密資料 + 解鎖材料」一併交畀人。
# 所以：**冇 passphrase 一律拒絕上傳**，寧可唔備份都唔上傳未加密快照。
WEBDAV_BACKUP_ENABLED = os.environ.get("KEYRELAY_WEBDAV_BACKUP_ENABLED", "0") != "0"
WEBDAV_URL = os.environ.get("KEYRELAY_WEBDAV_URL", "")
WEBDAV_USERNAME = os.environ.get("KEYRELAY_WEBDAV_USERNAME", "")
WEBDAV_PASSWORD = os.environ.get("KEYRELAY_WEBDAV_PASSWORD", "")
WEBDAV_REMOTE_DIR = os.environ.get("KEYRELAY_WEBDAV_REMOTE_DIR", "keyrelay-backups")
BACKUP_PASSPHRASE = os.environ.get("KEYRELAY_BACKUP_PASSPHRASE", "")
WEBDAV_BACKUP_SCHEDULED = os.environ.get("KEYRELAY_WEBDAV_BACKUP_SCHEDULED", "0") != "0"
WEBDAV_BACKUP_INTERVAL = float(os.environ.get("KEYRELAY_WEBDAV_BACKUP_INTERVAL", "86400"))
WEBDAV_KEEP = int(os.environ.get("KEYRELAY_WEBDAV_KEEP", "14"))
# WebDAV TLS 驗證：跟上游同一個 flag（SECURITY.md T7），測試環境先好關
WEBDAV_VERIFY_TLS = os.environ.get("KEYRELAY_WEBDAV_VERIFY_TLS", "1") != "0"

#!/usr/bin/env python3
"""KeyRelay credential health-check —— 一 run 就知邊把 key 衰，唔使再查 server.err。

背景（2026-10-29 實測）
    hcnsec gateway 對所有 chat/completions 回 HTTP 200 + **空 body**。引發咗兩個
    觀測盲點，令 dashboard「睇落健康」但其實全部壞：

      盲點 1（探活誤判）：內建 provider.py health_check 只睇 HTTP status code，
              200 就當 healthy —— 空 body 都照計 healthy。
      盲點 2（記錄缺失）：engine.py 遇到 200-非 JSON 原本直接 raise 500，
              繞過 failure path → 冇 record_failure、冇 cooldown、冇 request_failure
              event。所以 events 表查唔到任何失敗痕跡。

    （兩個盲點已經喺 server/proxy/provider.py + engine.py 修好；本腳本係獨立
     第二道防線 —— 唔靠 KeyRelay 自己報數，自己去 upstream 驗。）

檢查分三層，由平至貴（預設只行最平嗰層）：
    L1 離線   零成本、零網絡：唯讀 SQLite + events → 帳面狀態
    L2 探測   免費：GET {base}/v1/models → 驗 endpoint / auth 層面通唔通
    L3 實測   微成本：POST chat/completions max_tokens=1 → 唯一能證明「真係識答」
                        嘅檢查（就係捉 hcnsec 嗰種空 body 嘅唯一方法）

用法
    python3 tools/keyrelay_health_check.py                   # L1（唔使登入）
    python3 tools/keyrelay_health_check.py --api              # L1 + live pool 狀態
    python3 tools/keyrelay_health_check.py --probe            # L1 + L2
    python3 tools/keyrelay_health_check.py --deep --yes       # L1 + L2 + L3
    python3 tools/keyrelay_health_check.py --json             # 機器可讀輸出
    python3 tools/keyrelay_health_check.py --key-id 6         # 只查一把 key

認證（只有 --api / --probe / --deep 需要）
    --token <JWT>            或環境變數 KEYRELAY_TOKEN
    --user <name> --password <pw>  或環境變數 KEYRELAY_USER / KEYRELAY_PASSWORD
    都冇就用互動提示；密碼只喺記憶體用，唔會寫檔、唔會落 log、唔會入輸出。

退出碼
    0 = 全部健康（或未能下判斷）
    2 = 有 credential 唔健康
    1 = 執行錯誤（例如 DB 唔存在、登入失敗）
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(REPO_ROOT, "data", "vault.db")
DEFAULT_URL = "http://127.0.0.1:18317"

OK_S, WARN_S, BAD_S, UNK_S = "✅", "⚠️", "❌", "❔"

# 只用 stdlib（唔使 venv），而且刻意 bypass 環境 proxy —— 同 KeyRelay 自己
# trust_env=False 嘅做法一致，唔會俾 HTTP_PROXY 環境變數害到。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# --------------------------------------------------------------------------- HTTP
def http(method: str, url: str, headers: dict | None = None, body=None,
         timeout: float = 10.0) -> tuple[int | None, str, float, str]:
    """回 (status, body_text, latency_ms, transport_error)。"""
    hdrs = {"User-Agent": "KeyRelay-health-check/1.0"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    t0 = time.perf_counter()
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            text = r.read().decode("utf-8", "replace")
            return r.status, text, round((time.perf_counter() - t0) * 1000, 1), ""
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        return e.code, text, round((time.perf_counter() - t0) * 1000, 1), ""
    except Exception as e:
        return None, "", round((time.perf_counter() - t0) * 1000, 1), f"{type(e).__name__}: {e}"


def api_get(base_url: str, path: str, token: str):
    """GET 一個 /api/* 端點；成功回 dict，失敗回 None。"""
    st, text, _ms, _err = http("GET", base_url + path, headers={
        "Authorization": f"Bearer {token}",
        "Origin": base_url,          # origin_guard：人類 JWT 帶對 Origin 最穩陣
    })
    if st != 200:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def api_login(base_url: str, user: str, password: str) -> str:
    st, text, _ms, err = http("POST", base_url + "/api/login",
                              body={"username": user, "password": password})
    if st != 200:
        raise RuntimeError(f"login 失敗 HTTP {st} {err}: {text[:160]}")
    try:
        return json.loads(text)["session"]
    except Exception:
        raise RuntimeError(f"login 回應格式唔對: {text[:160]}")


def resolve_token(args, base_url: str) -> str | None:
    """攞 JWT：--token > KEYRELAY_TOKEN > --user/--password > 環境變數 > 互動提示。"""
    if args.token:
        return args.token
    env_tok = os.environ.get("KEYRELAY_TOKEN")
    if env_tok:
        return env_tok
    user = args.user or os.environ.get("KEYRELAY_USER")
    pw = args.password or os.environ.get("KEYRELAY_PASSWORD")
    if not user and sys.stdin.isatty():
        try:
            user = input("KeyRelay username: ").strip()
            import getpass
            pw = getpass.getpass("KeyRelay password: ")
        except (EOFError, KeyboardInterrupt):
            return None
    if user and pw:
        return api_login(base_url, user, pw)
    return None


# --------------------------------------------------------------------------- L1: DB
def read_db(db_path: str, since_ts: float):
    """唯讀開 vault.db：回 (credentials, per-key events, 全域統計)。"""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"搵唔到 vault.db：{db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        creds = [dict(r) for r in conn.execute(
            "SELECT id, name, provider, endpoint_base_url, endpoint_kind, provider_label, "
            "       priority, weight, discovered_at, discovered_models, expiry, owner_id "
            "FROM credentials ORDER BY priority, id")]
        per_key: dict[int, dict] = {}
        for r in conn.execute(
                "SELECT key_id, event, status, ts FROM events "
                "WHERE ts >= ? AND key_id IS NOT NULL ORDER BY ts", (since_ts,)):
            d = per_key.setdefault(r["key_id"], {
                "total": 0, "success": 0, "failure": 0, "last_ts": 0.0, "last_event": ""})
            d["total"] += 1
            if r["event"] == "request_success":
                d["success"] += 1
            elif r["event"] == "request_failure":
                d["failure"] += 1
            if r["ts"] > d["last_ts"]:
                d["last_ts"] = r["ts"]
                d["last_event"] = r["event"]
        glob = {
            "recent_failure": conn.execute(
                "SELECT COUNT(*) FROM events WHERE ts >= ? AND event='request_failure'",
                (since_ts,)).fetchone()[0],
            "recent_success": conn.execute(
                "SELECT COUNT(*) FROM events WHERE ts >= ? AND event='request_success'",
                (since_ts,)).fetchone()[0],
            "last_event_ts": conn.execute(
                "SELECT MAX(ts) FROM events").fetchone()[0] or 0,
        }
        return creds, per_key, glob
    finally:
        conn.close()


# --------------------------------------------------------------------------- L2/L3
def _norm_base(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    return base


def probe_models(base: str, secret: str, timeout: float = 8.0) -> dict:
    """L2：GET {base}/v1/models。免費（唔行 LLM），驗 endpoint / auth。"""
    base = _norm_base(base)
    out = {"ok": False, "status": None, "latency_ms": 0.0, "models": [], "error": ""}
    if not base:
        out["error"] = "冇 endpoint_base_url"
        return out
    st, text, ms, err = http("GET", base + "/v1/models",
                             headers={"Authorization": f"Bearer {secret}"}, timeout=timeout)
    out.update(status=st, latency_ms=ms)
    if st is None:
        out["error"] = err or "連唔到 upstream"
        return out
    if st != 200:
        out["error"] = f"HTTP {st}"
        return out
    try:
        payload = json.loads(text)
    except Exception:
        out["error"] = "body 非 JSON"
        return out
    data = payload.get("data", []) if isinstance(payload, dict) else []
    out["models"] = [m.get("id") for m in data if isinstance(m, dict) and m.get("id")]
    out["ok"] = True
    return out


def _pick_chat_model(discovered: list, override: str = "") -> str:
    """揀一個做 chat 探測用嘅 model。

    discovered_models 入面會混咗唔做 chat 嘅 model（embedding / asr / tts / realtime），
    同埋 KeyRelay 自己嘅 wildcard placeholder（"auto" / "*"）—— 呢啲唔可以直接用，
    否則探測結果會係「model 唔存在」而唔係「key 壞」，睇唔出真相。
    """
    if override:
        return override
    skip_tokens = ("auto", "embedding", "embed", "-asr", "-tts", "-realtime",
                   "whisper", "diarize", "moderation")
    cands = [m for m in (discovered or [])
             if isinstance(m, str) and m and not m.startswith("*")
             and not any(t in m.lower() for t in skip_tokens)]
    if not cands:
        return ""
    # 優先 flash / lite（快、啱 max_tokens=1 探測，亦平）
    fast = [m for m in cands
            if any(t in m.lower() for t in ("flash", "lite", "mini", "small"))]
    return fast[0] if fast else cands[0]


def probe_chat(base: str, secret: str, model: str, timeout: float = 20.0) -> dict:
    """L3：POST chat/completions max_tokens=1。**有微成本**，要 --deep --yes 先行。"""
    base = _norm_base(base)
    out = {"ok": False, "status": None, "latency_ms": 0.0, "error": "", "kind": ""}
    if not base:
        out["error"] = "冇 endpoint_base_url"
        return out
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}
    st, text, ms, err = http("POST", base + "/v1/chat/completions",
                             headers={"Authorization": f"Bearer {secret}"},
                             body=body, timeout=timeout)
    out.update(status=st, latency_ms=ms)
    if st is None:
        out["error"] = err or "連唔到 upstream"
        out["kind"] = "transport"
        return out
    if st in (401, 403):
        out["error"] = f"HTTP {st}（key 唔認）"
        out["kind"] = "auth"
        return out
    if st != 200:
        out["error"] = f"HTTP {st}"
        out["kind"] = "http"
        return out
    try:
        payload = json.loads(text)
    except Exception:
        # ★ hcnsec 嘅病徵：200 但 body 空 / 非 JSON
        out["error"] = "200 但 body 非 JSON（上游空回應）"
        out["kind"] = "empty_body"
        return out
    if not isinstance(payload, dict):
        out["error"] = "200 但 body 唔係 JSON object"
        out["kind"] = "bad_body"
        return out
    if payload.get("error"):
        out["error"] = "200 但 body 載住 error"
        out["kind"] = "error_body"
        return out
    if "choices" not in payload:
        out["error"] = "200 但 body 冇 choices"
        out["kind"] = "no_choices"
        return out
    out["ok"] = True
    return out


# --------------------------------------------------------------------------- 判定
def decide(pool_key: dict | None, ev: dict, models: dict | None, deep: dict | None) -> tuple[str, str]:
    """綜合所有證據 → (state, 理由)。state ∈ healthy / degraded / down / unverified / unknown。"""
    # L3 最權威：直接問 upstream 識唔識答
    if deep is not None:
        if deep.get("ok"):
            return "healthy", f"實測 chat 200（{deep.get('latency_ms')}ms）"
        kind = deep.get("kind")
        if kind == "auth":
            return "down", deep.get("error", "key 唔認")
        if kind in ("transport", "http"):
            return "degraded", deep.get("error", "")
        return "down", deep.get("error", "實測失敗")

    # L2：只證明 endpoint / auth 層面通，唔證明 chat 識答
    if models is not None:
        if models.get("ok"):
            return "unverified", f"/v1/models 通（{len(models.get('models') or [])} 個 model）"
        if models.get("status") in (401, 403):
            return "down", models.get("error", "")
        return "degraded", models.get("error", "")

    # 只有 L1：靠 pool 狀態 + events
    pk = pool_key or {}
    h = pk.get("health") or "unknown"
    fails = (ev or {}).get("failure", 0)
    if h == "disabled":
        return "down", "KeyRelay 已停用呢把 key"
    if h == "rate_limited":
        return "degraded", f"cooldown 中（{pk.get('cooldown_reason') or 'unknown'}）"
    if h == "degraded":
        return "degraded", f"failure_count={pk.get('failure_count')}"
    if h == "healthy":
        if fails:
            return "degraded", f"pool 話 healthy，但近 24h 有 {fails} 次失敗記錄（矛盾）"
        return "healthy", f"success={pk.get('success_count')} failure={pk.get('failure_count')}"
    if fails:
        return "degraded", f"近 24h 有 {fails} 次失敗記錄"
    return "unknown", "冇足夠證據（用 --probe / --deep 驗）"


STATE_ICON = {"healthy": OK_S, "degraded": WARN_S, "down": BAD_S,
              "unverified": UNK_S, "unknown": UNK_S}
STATE_ORDER = {"down": 0, "degraded": 1, "unverified": 2, "unknown": 3, "healthy": 4}


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(
        description="KeyRelay credential health-check（免費為主；--deep 先有微成本）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB, help=f"vault.db 路徑（預設 {DEFAULT_DB}）")
    ap.add_argument("--url", default=DEFAULT_URL, help=f"KeyRelay base URL（預設 {DEFAULT_URL}）")
    ap.add_argument("--token", default="", help="管理員 JWT（唔想就靠 --user/--password 或環境變數）")
    ap.add_argument("--user", default="", help="KeyRelay 用戶名")
    ap.add_argument("--password", default="", help="KeyRelay 密碼（建議用環境變數 KEYRELAY_PASSWORD）")
    ap.add_argument("--api", action="store_true", help="讀 live /api/health（pool 實時狀態）")
    ap.add_argument("--probe", action="store_true", help="免費 upstream 探測：GET /v1/models")
    ap.add_argument("--deep", action="store_true", help="實測 chat/completions max_tokens=1（微成本）")
    ap.add_argument("--yes", action="store_true", help="確認 --deep 嘅成本（冇佢 --deep 唔會行）")
    ap.add_argument("--key-id", type=int, default=0, help="只查呢個 credential id")
    ap.add_argument("--model", default="", help="指定做 chat 探測用嘅 model（預設自動揀）")
    ap.add_argument("--deep-timeout", type=float, default=30.0, help="--deep 嘅 timeout 秒數（預設 30）")
    ap.add_argument("--hours", type=int, default=24, help="events 統計窗口（小時，預設 24）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="JSON 輸出")
    args = ap.parse_args()

    base_url = args.url.rstrip("/")
    since_ts = time.time() - args.hours * 3600
    wants_api = args.api or args.probe or args.deep

    # ---- L1：離線帳面 ----
    try:
        creds, per_key_events, glob = read_db(args.db, since_ts)
    except FileNotFoundError as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"❌ 讀 DB 出錯：{type(e).__name__}: {e}", file=sys.stderr)
        return 1

    if args.key_id:
        creds = [c for c in creds if c["id"] == args.key_id]
        if not creds:
            print(f"❌ 搵唔到 credential id={args.key_id}", file=sys.stderr)
            return 1

    # ---- 認證（只有要打 API 先需要）----
    token = None
    if wants_api:
        try:
            token = resolve_token(args, base_url)
        except Exception as e:
            print(f"❌ {e}", file=sys.stderr)
            return 1
        if not token:
            print("❌ 需要管理員 JWT 先可以讀 /api/*。\n"
                  "   用 --token / KEYRELAY_TOKEN，或者 --user + --password。\n"
                  "   （淨想睇離線帳面就唔使登入，唔加 --api/--probe/--deep 即可。）",
                  file=sys.stderr)
            return 1

    # ---- live pool 狀態 ----
    pool_by_id: dict[int, dict] = {}
    pool_meta: dict = {}
    if token and args.api:
        h = api_get(base_url, "/api/health", token)
        if h:
            for k in (h.get("keys") or []):
                pool_by_id[k.get("key_id")] = k
            pool_meta = {"gateway_state": h.get("gateway_state"),
                         "providers": h.get("providers") or []}

    # ---- L2 / L3 ----
    secrets: dict[int, str] = {}
    if token and (args.probe or args.deep):
        for c in creds:
            s = api_get(base_url, f"/api/vault/{c['id']}/secret", token)
            if s and s.get("secret"):
                secrets[c["id"]] = s["secret"]

    deep_ran = bool(args.deep and args.yes)
    if args.deep and not args.yes:
        print("⚠️  --deep 會真實 call 上游（max_tokens=1，有微成本）。"
              "要行就加 --yes。", file=sys.stderr)

    results = []
    for c in creds:
        cid = c["id"]
        ev = per_key_events.get(cid, {"total": 0, "success": 0, "failure": 0,
                                      "last_ts": 0, "last_event": ""})
        pk = pool_by_id.get(cid)
        models_res = None
        if args.probe and cid in secrets:
            models_res = probe_models(c.get("endpoint_base_url") or "", secrets[cid])
        deep_res = None
        if deep_ran and cid in secrets:
            try:
                models_list = json.loads(c.get("discovered_models") or "[]")
            except Exception:
                models_list = []
            if not isinstance(models_list, list):
                models_list = []
            if args.model:
                model = args.model
            else:
                model = _pick_chat_model(models_list)
            if not model:
                deep_res = {"ok": False, "status": None, "latency_ms": 0.0,
                            "error": "搵唔到可以做 chat 嘅 model（用 --model 指定）",
                            "kind": "no_model"}
            else:
                deep_res = probe_chat(c.get("endpoint_base_url") or "", secrets[cid],
                                      model, timeout=args.deep_timeout)
                deep_res["model"] = model
        state, reason = decide(pk, ev, models_res, deep_res)
        results.append({
            "id": cid, "name": c.get("name"), "provider": c.get("provider"),
            "provider_label": c.get("provider_label"),
            "endpoint": c.get("endpoint_base_url"), "priority": c.get("priority"),
            "state": state, "reason": reason,
            "pool_health": (pk or {}).get("health"),
            "pool_last_probe_ok": (pk or {}).get("last_probe_ok"),
            "failure_count": (pk or {}).get("failure_count"),
            "success_count": (pk or {}).get("success_count"),
            "events_24h": ev,
            "models_probe": models_res,
            "deep_probe": deep_res,
            "discovered_models": (len(json.loads(c.get("discovered_models") or "[]"))
                                  if (c.get("discovered_models") or "").startswith("[") else 0),
        })

    results.sort(key=lambda r: (STATE_ORDER.get(r["state"], 9), r["id"]))

    # ---- 輸出 ----
    if args.as_json:
        print(json.dumps({"generated_at": time.time(),
                          "db": args.db, "api": base_url,
                          "pool": pool_meta, "global": glob,
                          "credentials": results}, ensure_ascii=False, indent=2))
    else:
        print(f"KeyRelay credential health-check  ·  {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  DB={args.db}")
        if wants_api:
            print(f"  API={base_url}  layers=" +
                  ("L1" + ("+L2" if args.probe else "") + ("+L3" if deep_ran else "")))
        else:
            print("  layers=L1（離線帳面；--probe / --deep 先會打 upstream）")
        print()
        hdr = f"{'ID':>3}  {'名稱':<22} {'Provider':<10} {'狀態':<11} {'判定依據'}"
        print(hdr)
        print("-" * max(len(hdr), 78))
        for r in results:
            ev = r["events_24h"]
            tail = ""
            if ev.get("total"):
                tail = f"  [近24h 成功{ev['success']}/失敗{ev['failure']}]"
            print(f"{r['id']:>3}  {str(r['name'])[:22]:<22} "
                  f"{str(r.get('provider_label') or r.get('provider'))[:10]:<10} "
                  f"{STATE_ICON.get(r['state'], '?')} {r['state']:<9} {r['reason']}{tail}")
        print()
        # 盲點提示
        trap = [r for r in results
                if r.get("pool_health") == "healthy" and r["state"] != "healthy"]
        if trap:
            print(f"⚠️  矛盾警報：{len(trap)} 把 key 內建 pool 話 healthy，但獨立檢查唔健康"
                  f"（{[r['id'] for r in trap]}）")
            print("    → 內建 health_check 只睇 status code，對「200 但空 body」上游會誤報健康。")
        if not deep_ran and any(r["state"] == "unverified" for r in results):
            print("ℹ️  有 credential 標 unverified：/v1/models 通咗，但 chat 未驗。"
                  "加 --deep --yes 先可以實測。")
        gw = pool_meta.get("gateway_state")
        if gw:
            print(f"ℹ️  KeyRelay gateway_state = {gw}")
        print(f"ℹ️  近 {args.hours}h events：成功 {glob.get('recent_success')} / "
              f"失敗 {glob.get('recent_failure')}")
        print()
        bad = [r for r in results if r["state"] in ("down", "degraded")]
        unknown = [r for r in results if r["state"] in ("unknown", "unverified")]
        if bad:
            print(f"❌ 結論：{len(bad)}/{len(results)} 把 credential 唔健康 → "
                  f"{', '.join(str(r['id']) for r in bad)}")
        elif unknown:
            print(f"⚠️ 結論：{len(results)} 把之中有 {len(unknown)} 把**未能判斷**"
                  f"（{', '.join(str(r['id']) for r in unknown)}）—— 唔等於健康，"
                  f"要 --probe / --deep 先有定數")
        else:
            print(f"✅ 結論：{len(results)} 把 credential 全部健康")

    return 2 if any(r["state"] in ("down", "degraded") for r in results) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中斷", file=sys.stderr)
        sys.exit(1)

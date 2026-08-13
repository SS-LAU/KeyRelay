#!/usr/bin/env python3
"""
KeyRelay — 真·client E2E（manual, 用真 quota）

⚠️ 呢個 script 打真·upstream（預設 SiliconFlow），會消耗真·API quota。
   唔好放入 CI 自動跑。手動執行，驗收完就收。

用法：
    python scripts/real_e2e.py \
        --key-path ~/Desktop/api.siliconflow.cn.txt \
        --upstream https://api.siliconflow.cn/v1 \
        --model Qwen/Qwen2.5-7B-Instruct

會做：
    1. setup        —— bootstrap vault + 派 proxy_token + recovery_key
    2. add key      —— 加 provider=openai 嘅真 key
    3. non-stream   —— 驗 200 + content + usage
    4. stream       —— 驗 data:[DONE] + 抽到真 usage
    5. metrics      —— 驗 cost_usd>0（要 model 有 pricing）

用 TestClient 跑真·app（middleware / routes / engine 全真），上游真·provider。
"""
import argparse
import os
import sys
import tempfile

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, REPO_ROOT)


def main():
    ap = argparse.ArgumentParser(description="KeyRelay real upstream E2E (uses real quota)")
    ap.add_argument("--key-path", default=os.path.expanduser("~/Desktop/api.siliconflow.cn.txt"),
                    help="path to provider API key file")
    ap.add_argument("--upstream", default="https://api.siliconflow.cn/v1",
                    help="OpenAI-compatible base URL")
    ap.add_argument("--model", default="Qwen/Qwen2.5-7B-Instruct",
                    help="model id available on the upstream")
    ap.add_argument("--password", default="E2EtestPass99")
    ap.add_argument("--max-tokens", type=int, default=16)
    args = ap.parse_args()

    # 必須喺 import config 之前 set，engine 會讀 KEYVAULT_OPENAI_URL
    os.environ["KEYVAULT_OPENAI_URL"] = args.upstream

    import server.config as config
    tmp = tempfile.mkdtemp(prefix="kr_e2e_")
    config.DB_PATH = os.path.join(tmp, "vault.db")

    import server.db as db
    db.init_db()
    import server.main as m
    from server.proxy import router as _router, metrics as _metrics

    with open(args.key_path) as f:
        KEY = f.read().strip()
    MODEL = args.model
    # test-only：畀個 pricing 入 MODEL_CAPABILITIES，等真·data 上 streaming cost 計到 >0。
    # 若你嘅 model 本身冇 pricing，cost_usd≈0 唔係 bug，只係缺定價。
    _router.MODEL_CAPABILITIES[MODEL] = {"type": "chat", "input_cost": 0.0001,
                                         "output_cost": 0.0001, "context": 32768,
                                         "providers": ["openai"]}

    from fastapi.testclient import TestClient
    c = TestClient(m.app, base_url="http://127.0.0.1:18317")
    ORIGIN = config.EXPECTED_ORIGIN
    PW = args.password

    print("== 1) setup ==")
    r = c.post("/api/setup", json={"password": PW, "confirm": PW, "username": "admin"},
               headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    s = r.json()
    ptok = s["proxy_token"]
    print("  setup ok | proxy_token len", len(ptok), "| recovery_key?", bool(s.get("recovery_key")))

    print("== 2) add key (provider=openai) ==")
    r = c.post("/api/vault", json={"name": "sf", "secret": KEY, "provider": "openai", "models": [MODEL]},
               headers={"X-Session-Token": s["session"], "X-CSRF-Token": s["csrf"], "Origin": ORIGIN})
    assert r.status_code == 200, r.text
    print("  add key ok | cid", r.json()["id"], "| proxy_ready", m.engine.proxy_ready())

    AUTH = {"Authorization": f"Bearer {ptok}"}

    print("== 3) NON-STREAM chat ==")
    r = c.post("/v1/chat/completions",
               json={"model": MODEL, "messages": [{"role": "user", "content": "say hi in 3 words"}],
                     "max_tokens": args.max_tokens}, headers=AUTH)
    print("  status", r.status_code)
    if r.status_code == 200:
        j = r.json()
        print("  content:", j["choices"][0]["message"]["content"])
        print("  usage:", j.get("usage"))
    else:
        print("  ERR", r.text)

    print("== 4) STREAM chat ==")
    r = c.post("/v1/chat/completions",
               json={"model": MODEL, "messages": [{"role": "user", "content": "count 1 to 3"}],
                     "max_tokens": max(args.max_tokens * 2, 32), "stream": True}, headers=AUTH)
    print("  status", r.status_code)
    if r.status_code == 200:
        body = r.text
        print("  has 'data: [DONE]':", "data: [DONE]" in body)
        print("  has 'data:':", "data:" in body)
        usage = None
        for blk in body.split("\n\n"):
            for line in blk.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                p = line[len("data:"):].strip()
                if p == "[DONE]":
                    continue
                try:
                    o = __import__("json").loads(p)
                    if o.get("usage"):
                        usage = o["usage"]
                except Exception:
                    pass
        print("  stream usage:", usage)
    else:
        print("  ERR", r.text)

    print("== 5) METRICS ==")
    snap = _metrics.metrics.snapshot()
    print("  cost_usd:", snap["cost_usd"], "| tokens:", snap["tokens"],
          "| by_provider:", snap["by_provider"])
    print("  success_rate:", snap["success_rate"], "| total_requests:", snap["total_requests"])


if __name__ == "__main__":
    main()

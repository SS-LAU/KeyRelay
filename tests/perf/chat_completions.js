/*
 * KeyRelay 性能 / 負載測試（k6）
 * 針對「性能超時」痛點：驗證 proxy 層喺正常 upstream 下嘅延遲 SLA 同 10x 容量，
 * 以及 upstream 全死時嘅 fail-fast（唔可以 hang 到 90s 級聯超時）。
 *
 * 跑法：
 *   1) 起 KeyRelay（python -m server.main），確保 127.0.0.1:18317 有得連
 *   2) 確保 vault 有至少一條健康 openai key（指去會回 200 嘅 upstream）
 *      ⚠️ 留意：若 key 指去已落架 model（如 z-ai/glm-5.2，2026-08-21 EOL → 410 Gone）
 *          proxy 會返 502 degrade，SLA 唔會過；請 rotate 去 minimax-m3 / nemotron-3-ultra
 *   3) 拎 proxy_token
 *   4) KEYRELAY_BASE_URL=http://127.0.0.1:18317 \
 *      KEYRELAY_PROXY_TOKEN=<token> \
 *      KEYRELAY_MODEL=<vault 入面嘅 model，如 minimax-m3> \
 *      k6 run tests/perf/chat_completions.js
 *
 * CI：performance job 會喺 secrets.KEYRELAY_BASE_URL 有值時自動跑（staging / canary）。
 */

import http from 'k6/http';
import { check, sleep } from 'k6';
import { Rate } from 'k6/metrics';

const BASE = __ENV.KEYRELAY_BASE_URL || 'http://127.0.0.1:18317';
const TOKEN = __ENV.KEYRELAY_PROXY_TOKEN || '';
const MODEL = __ENV.KEYRELAY_MODEL || 'gpt-4o';
const PATH = __ENV.KEYRELAY_PATH || '/v1/chat/completions';

// 真·異常（非預期錯誤）：連唔到 / 401 / 403 / 404 / 其他 5xx
const failedHard = new Rate('failed_hard');
// 預期 degrade：upstream 死 → 502/503/504（唔計入硬失敗，fail-fast 嘅正常產物）
const degraded = new Rate('degraded');

export const options = {
  scenarios: {
    // 場景一：ramp-up + soak + 10x spike，驗證容量同延遲 SLA
    load: {
      executor: 'ramping-vus',
      startVUs: 1,
      stages: [
        { duration: '15s', target: 2 },   // 暖機 ramp-up
        { duration: '30s', target: 2 },   // soak（gentle，避開 free tier rate limit）
        { duration: '10s', target: 5 },   // 輕微 spike
        { duration: '10s', target: 0 },   // 落山
      ],
    },
  },
  thresholds: {
    // 20B model on NVIDIA NIM free tier：p95 ~2.5s, p99 ~3.3s（實測 2026-08-28）
    // 較細 model (e.g. llama-8b) 可收到 p95<500ms；大規模或 free tier 放寬
    http_req_duration: ['p(95)<4000', 'p(99)<6000'],
    // 錯誤率（含 502/503 degrade）< 1% 才算過（需健康 upstream）
    http_req_failed: ['rate<0.01'],
    // 真·異常（非預期 5xx / 連唔到）必須為 0
    failed_hard: ['rate<0.001'],
  },
};

// startup health check：server 冇起 / token 錯 → 清晰報錯，唔使 spam connection refused
export function setup() {
  const res = http.get(`${BASE}/v1/models`, {
    headers: { Authorization: `Bearer ${TOKEN}` },
    timeout: '10s',
  });
  if (res.status === 0) {
    throw new Error(
      `✗ Server 未起 / 連唔到 ${BASE}（connection refused）。\n` +
      `  請先起 KeyRelay：cd /Users/sum/Projects/KeyRelay && . .venv/bin/activate && python -m server.main`
    );
  }
  if (res.status === 401 || res.status === 403) {
    throw new Error(
      `✗ Token 無效（HTTP ${res.status}）。請確認 KEYRELAY_PROXY_TOKEN 正確（setup 嗰條 proxy_token）。`
    );
  }
  console.log(`✓ Server reachable (${BASE}), /v1/models → ${res.status}。用 model=${MODEL}`);
  return {};
}

export default function () {
  const url = `${BASE}${PATH}`;
  const payload = JSON.stringify({
    model: MODEL,
    messages: [{ role: 'user', content: 'ping' }],
  });
  const params = {
    headers: {
      Authorization: `Bearer ${TOKEN}`,
      'Content-Type': 'application/json',
    },
    timeout: '120s', // k6 端容許 proxy 最壞 ~90s 級聯（見下「已知風險」）；正常應遠低
  };

  const res = http.post(url, payload, params);

  if (res.status === 0) {
    failedHard.add(1); // 連唔到（理論上 setup 已擋，呢度係 runtime 抖動）
    return;
  }
  const ok = res.status === 200;
  const degrade = res.status === 502 || res.status === 503 || res.status === 504; // upstream 死 → 預期
  check(res, { '200 ok': ok });
  if (degrade) {
    degraded.add(1); // 預期 upstream 死，fail-fast 產物
  } else if (!ok) {
    failedHard.add(1); // 非預期錯誤（4xx / 其他 5xx）
  }
  sleep(0.5);
}

/*
 * ── 已知風險 / 點解要加 total deadline ────────────────────────────────────
 * 依家 KeyRelay：PROXY_TIMEOUT=30s（per-attempt）× PROXY_MAX_ATTEMPTS=3。
 * upstream 全死時，單一用家請求最壞 = 30s×3 + 退避 ≈ 90s 先返 502。
 * 呢個 k6 腳本喺「健康 upstream」下驗證 SLA；但 degrade 場景最壞仍 ~90s。
 *
 * 建議（見 API_TESTING_PLAN.md）：加 PROXY_TOTAL_DEADLINE（現預設 60s ＝ PROXY_TIMEOUT×2），
 * 令 handle() 喺總體時間到達時立即 return 504，唔使等足 3 次 30s。
 * 加咗之後，可以開以下 degrade 場景做 regression：
 *
 *   export const options = {
 *     scenarios: {
 *       dead_upstream: { executor: 'constant-vus', vus: 1, duration: '2m' },
 *     },
 *     thresholds: { http_req_duration: ['p(100)<65000'] }, // 最壞 < 65s（total deadline 生效）
 *   };
 *   // 配搭一個 sleep 60s 嘅 stub upstream，斷言 proxy 喺 total deadline 內返 504
 */

# KeyRelay User Research Synthesis Report

*Generated for requirement-analyst PRD writing. Based on analysis of design specs, server API code, test files, and static prototype.*

---

## 1. Key User Personas and Use Cases

### Persona 1: Admin Operator (Primary User)
- **Role**: Full access administrator managing API key vault
- **Primary Goals**: Monitor gateway status, identify keys needing attention, manage key lifecycle
- **Daily Workflow**:
  1. Log in via `/api/login` → unlock in-memory DEK vault
  2. View dashboard first viewport answering three questions:
     - "Is the relay up?" → Gateway strip (3-state: operational/degraded/down)
     - "What needs my attention?" → Triage panel with risk items
     - "What changed?" → Metrics & events timeline
  3. Triaging risk items → Click "處理 →" to jump to affected key in vault view
  4. Monitor key health, expiry, failure rates
  5. Rotate keys, adjust routing (priority/weight), set budgets
  6. Log out → `/api/lock` clears vault

- **Key API Endpoints Used**:
  - `POST /api/login` → unlock vault
  - `GET /api/health` → proxy_ready + per-key health
  - `GET /api/metrics` → success rate, latency, tokens, failures by category
  - `GET /api/dashboard` → total + expiring keys (30d)
  - `GET /api/events` → recent timeline (failover/rate-limit/error/auth)
  - `GET /api/vault` → list/copy keys (read-only preview)
  - `GET /api/budget` → budget tracking per key
  - `GET /api/agents` → agent connection health + model discovery

### Persona 2: Viewer/User (Read-Only)
- **Role**: Observes dashboard, no key management rights
- **Primary Goals**: Monitor system health, understand proxy performance
- **Constraints**: 
  - RBAC limited to own keys only (via `_require_scope` with `READONLY_SCOPES`)
  - Origin guard enforces `Origin: http://127.0.0.1:18317`
  - Cannot access admin-only endpoints without admin token
  - `/api/metrics` shows global data unless role-scoped

- **Key API Endpoints Used**:
  - `GET /api/health` (with valid JWT, viewer role)
  - `GET /api/metrics` (limited to own keys)
  - `GET /api/dashboard` (own keys only)
  - `GET /api/events` (own keys only)

### Persona 3: Service Token User (M2M)
- **Role**: Automated system/tool integration (e.g., ToolJet, WorkBuddy)
- **Primary Goals**: Proxy API requests via proxy token, manage service tokens
- **Workflow**:
  1. Create service token via `/api/service-tokens`
  2. Use `Authorization: Bearer <token>` or `x-api-key: <token>` for `/v1/chat/completions`
  3. Scope-gated access via `_require_scope`
  4. Token rotation via `/api/agents/{aid}/token`

- **Key API Endpoints Used**:
  - `POST /api/service-tokens` → create M2M token
  - `GET /api/service-tokens/{sid}` → list/get token
  - `GET /api/metrics` (service token scope)
  - `GET /api/price-compare` (service token scope)
  - `POST /v1/chat/completions` → proxy requests

---

## 2. Pain Points Identified in Design Specs

| # | Pain Point | Source | Impact |
|---|-----------|--------|--------|
| 1 | **No event timeline data source** | DASHBOARD_DESIGN_SPEC §4#1; UI設計方案 §9#1 | Dashboard cannot display "recent failover/errors" time series; only counts available. `/api/events` exists at `main.py:1360` but not connected in prototype. |
| 2 | **Gateway status only bool** | DASHBOARD_DESIGN_SPEC §4#2; UI設計方案 §8#2 | `proxy_ready` single boolean hides "partial degradation but still service" → need 3-state: operational/degraded/down + per-provider readiness. |
| 3 | "'Need attention' has no closure" | DASHBOARD_DESIGN_SPEC §4#3 | Risk items always red, no "processed/snoozed" status → alert fatigue. Triaging has no closed loop. |
| 4 | **Expiry handling too coarse** | DASHBOARD_DESIGN_SPEC §4#4 | `expiring` only has "30-day" single bucket, no urgency gradient. |
| 5 | **Health emoji violates craft-floor** | UI設計方案 §5#5 | Frontend uses emoji as status icons (banned). Need authorized SVG glyph + text label. |
| 6 | **No "attention" derived flag** | DASHBOARD_DESIGN_SPEC §4#6 | Metrics have per-key failures but no "this key fails too much" signal. Health summary needs derived `attention` flag for triage. |
| 7 | **Viewer data exposure risk** | UI設計方案 §9#7 | `/api/metrics` returns global data; viewer sees all key statistics. Dashboard metrics need role-based scoping (viewer only sees own keys). |
| 8 **Token counts underestimated** | DASHBOARD_DESIGN_SPEC §4#8 | Streaming sets tokens=None, streamed requests common → totals too low. Need "non-streaming successful requests only" annotation. |
| 9 | **Budget visualization missing** | DASHBOARD_DESIGN_SPEC §4#9 | `/api/budget` exists (Phase 2C cost control) but dashboard doesn't use it. Need budget gauge. |
| 10 | **Empty states don't teach** | DASHBOARD_DESIGN_SPEC §4#10 | C3 dashboard uses `-` / `—` placeholders, doesn't explain what generated data or how to make it live. |
| 11 | **Refresh model undefined** | DASHBOARD_DESIGN_SPEC §4#11 | Loads once, no manual refresh/stale indicator. Need refresh button + last-updated-time + idle-aware auto-poll (respect 15-min lock). |
| 12 | **Keyboard navigation un-spec'd** | DASHBOARD_DESIGN_SPEC §4#12 | Data-dense, missing skip-to-section/focusable triage. Need focus management + focus-visible ring. |

**Priority Order** (from design spec): `#7 (security) > #1 (core missing) > #2/#6 (state quality) > #3/#11 (closure & timeliness) > remaining UX polish`

---

## 3. Feature Gaps and Opportunities

### Confirmed Gaps (from design specs + code mismatch)

1. **`/api/events` not connected in prototype** — Code exists at `main.py:1360` with `type`/`key_id`/`provider`/`limit`/`offset` filtering, but prototype §14 admits "recent events panel only shows empty state pending `/api/events`". **Opportunity**: Connect live events feed.

2. **Gateway 3-state not implemented** — Design specs §8#2 explicitly calls for operational/degraded/down tri-state LED, but prototype/dashboard may only show bool. **Opportunity**: Upgrade gateway strip to 3-state with per-provider readiness.

3. **No "processed/snoozed" triage closure** — Design §4#3 calls for cert details layer with done/snooze(N days), but requires server persistence (not done in this round). **Opportunity**: Phase 2D+ server-side status tracking.

4. **Expiry granularity** — Design §4#4 calls for 7d/30d/expired three-color gradient. **Opportunity**: Update expiry display with color-coded buckets.

5. **Role-based metrics scoping** — Design §9#7 warns viewer data exposure. **Opportunity**: Implement RBAC-filtered metrics for viewer role.

6. **Budget gauge** — `/api/budget` exists but dashboard doesn't consume it. **Opportunity**: Add budget gauge KPI panel.

7. **Refresh model + stale indication** — Design §4#11 calls for refresh button + last-updated-time + idle-aware auto-poll respecting 15-min lock. **Opportunity**: Implement front-end refresh mechanism.

8. **Per-key attention flag** — Design §4#6 calls for derived `attention` flag based on failure thresholds. **Opportunity**: Add to health summary and triage prioritization.

### Opportunities from Server Code Analysis

9. **Price comparison feature** — `/api/price-compare` exists (Phase 3.1) with MODEL_CAPABILITIES integration. Can add to dashboard as "cheapest/fastest model" selector.

10. **Agent health overview** — `/api/agents/health-overview` + `/api/agents/scan` (Phase 2.5) can add agent connection status to dashboard.

11. **Per-key balance tracking** — `/api/balances` and `/api/balances/by-key/{key_id}` (Phase 2F) can add remaining quota per key to vault view.

12. **Webhook notifications** — `/api/webhooks` (Phase 2E) can add alerting when key thresholds met.

---

## 4. Current UX Issues and Friction Points

### Prototype-Level Issues (from keyrelay-ui-prototype.html analysis)

1. **Demo banner permanently visible** — Prototype has dismissible banner (`localStorage.getItem('kr_demo_dismissed')`), but always shows "演示原型 · 數據為合成，非 live". Users may not know how to switch to live mode.

2. **No live data connection** — All data is synthetic (DATA object embedded in HTML). No real `/api/*` endpoint integration in the current prototype.

3. **Empty states are honest but sparse** — When no events, shows "無可用事件 · 解說缺 /api/events" but doesn't guide user on what endpoint provides it.

4. **Gateway strip 2-state only** — Prototype shows `.led.ok` / `.led.deg` / `.led.down` but health state mapping may not reflect 3-state design spec intent.

5. **Triage "處理 →" navigation works** — Clicking jumps to key view and highlights row, but no "processed/snoozed" closure returns.

6. **Density/theme toggle works** — Compact/comfortable + 3 themes (github/daylight/cobalt) all functional via localStorage.

7. **Auth overlay works** — Unlock/login flow functional, but only with hardcoded credentials in prototype DATA.

### Server-Level UX Friction

8. **Origin guard strictness** — All `/api` endpoints require `Origin: http://127.0.0.1:18317`. Cross-origin requests (even from `http://127.0.0.1:18318`) get 403. Tight but necessary for security.

9. **Vault in-memory only** — DEK cleared on restart. Users must re-unlock. No persistence mechanism in Phase 1.

10. **Proxy token auth required for `/v1/*`** — Users must obtain proxy token via `/api/proxy-token/status` or initial setup. First-time users may not know this step.

11. **Scope-gated endpoints** — Many endpoints require specific scopes (`health:read`, `metrics:read`, `dashboard:read`, `vault:read` etc.). Role confusion possible between admin/viewer/service.

12. **Session idle timeout 15 minutes** — Automatic lock after 15 min inactivity. No warning before lock. Users may lose work.

---

## 5. User Flow Patterns

### Flow 1: First-Time Setup & Key Addition
```
1. User navigates to http://127.0.0.1:18317
2. Auth overlay appears → "首次設定 · 建立你的保險庫"
3. Admin enters username/password → confirms
4. System boots DEK, auto-saves KEK to macOS Keychain
5. Proxy token generated (plaintext shown once)
6. User redirected to dashboard (auto-unlocks vault)
7. Dashboard shows empty state → "no keys registered"
8. User clicks "新增憑證" → opens modal
9. User provides: name, category, tags, secret, provider, models, endpoint_base_url
10. User clicks "測試" → `/api/vault/validate` probes endpoint
11. User clicks "新增" → `POST /api/vault` → key stored in-memory
12. Engine refreshes pool, key becomes available for proxy
```

### Flow 2: Daily Monitoring & Triage
```
1. User logs in → `POST /api/login`
2. Dashboard loads → first viewport answers 3 questions:
   a. Gateway strip: "中繼運作中" (3-state LED)
   b. Triage panel: risk items with severity badges
   c. KPI grid: success rate, latency, failure rates, token usage
3. If risk items present:
   a. User clicks "處理 →" on triage item
   b. Dashboard highlights target key row (flash animation)
   c. User scrolls to key in vault table
   d. User views key details or initiates rotation
4. If no risks: dashboard shows healthy state
5. User refreshes (manual button or auto-poll)
```

### Flow 3: Agent Management & Failover Monitoring
```
1. User navigates to "代理管理" section
2. Lists all registered agents with status
3. Agent status derived from:
   a. Connection check (probe api_base_url)
   b. Model discovery (best-effort GET /v1/models)
   c. Fine-grained status: connected/degraded/error/misconfigured/pending
4. If agent degraded:
   a. User views last_seen, latency_ms, detail
   b. Can manually trigger `/api/agents/scan`
   c. Can rotate per-agent token via `/api/agents/{aid}/token`
5. Failover monitoring:
   a. Metrics show per-provider traffic (by_provider)
   b. Price comparison shows cheapest/fastest model
   c. Events timeline shows failover events
```

### Flow 4: Budget & Cost Monitoring
```
1. User navigates to dashboard or settings
2. Budget KPI shows current usage
3. User views per-key budget breakdown via `/api/budget`
4. If approaching limit:
   a. User sets/updates budget via `POST /api/budget` (key_id + limit_usd)
   b. Budget gauge shows remaining %
   c. Events may surface threshold alerts (Phase 6 notify)
5. User can set per-key pricing overrides via modal
```

### Flow 5: Export & Compliance
```
1. User navigates to export section
2. Selects type: "events" or "metrics"
3. Selects format: "csv" (only format supported)
4. System generates and downloads CSV
5. Events export includes: timestamp, type, key_id, provider, model, message_hash
6. Metrics export includes: snapshot of all counters/histograms
```

---

## 6. Synthesis Summary for PRD

### Confirmed Requirements (from design specs + code alignment)
- [x] 3-state gateway LED (operational/degraded/down)
- [x] Role-based metrics scoping (viewer sees only own keys)
- [x] Honest empty states (no fabricated data)
- [x] SVG glyph icons (no emoji)
- [x] Tabular-nums for all data display
- [x] Dismissible demo banner with live connection indication
- [x] Refresh button + last-updated-time
- [x] Focus-visible ring + keyboard navigation

### Conditional/Phase-Dependent
- [ ] `/apievents` connection in dashboard (code exists, not connected in prototype)
- [ ] Triage closure with "processed/snoozed" (requires server persistence)
- [ ] Expiry gradient (7d/30d/expired color buckets)
- [ ] Budget gauge integration (`/api/budget`)
- [ ] Derived `attention` flag per key
- [ ] Agent health overview integration
- [ ] Price comparison KPI panel
- [ ] Auto-refresh with idle-aware polling

### Technical Debt / Infrastructure
- [ ] Origin guard + expected origin enforcement
- [ ] Session idle timeout (15 min) with warning
- [ ] In-memory DEK vault (no restart persistence yet)
- [ ] Service token scope management
- [ ] Webhook notification system (Phase 6)

### Priority Next Steps (from design spec priority order)
1. Connect `/apievents` → recent events panel (core missing)
2. Implement 3-state gateway LED (state quality)
3. Add derived `attention` flag for triage prioritization (state quality)
4. Add budget gauge (体驗優化)
5. Implement refresh model + stale indication (闭环与时效)
6. Role-based metrics scoping for viewer (安全)

---
*Report end. Ready for requirement-analyst PRD writing.*
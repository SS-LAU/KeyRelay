# KeyRelay Security

## T7: TLS Verification

KeyRelay mandates TLS verification for all upstream provider connections. The configuration defaults are:

- **`VERIFY_UPSTREAM_TLS`**: `True` (default in `server/config.py`)
- All `httpx.AsyncClient` instances created via `engine.make_client()` must have `verify=True, trust_env=False`
- Provider health checks (`provider.health_check()`) must also use `verify=True`

Rationale: Prevent MITM / downgrade attacks when forwarding requests to external providers.

### Config
```python
# server/config.py
VERIFY_UPSTREAM_TLS = True
```

### Engine
- `engine.make_client("openai")` → returns `httpx.AsyncClient(verify=True, trust_env=False, ...)`
- `engine.make_client("anthropic")` → same

### Provider Health Check
- `provider.health_check(api_key, url)` → internally uses `httpx.Client(verify=True, trust_env=False)`

### Tests
- `tests/test_security_tls_verify.py` — config default + client TLS flags
- `tests/test_upstream_tls_verify.py` — health check + discovery client verify flags

## T3: Content-Security-Policy Header

KeyRelay adds a restrictive CSP header to all API responses to reduce XSS risk in the dashboard UI.

### Header Value
```
Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' https://127.0.0.1:18317; frame-ancestors 'none';
```

### Where It's Applied
All `/api/*` endpoints via FastAPI middleware (`main.py`). The header is set on every response leaving the application.

### Rationale
Reduces XSS surface for the in-browser dashboard. Since the app only runs on `127.0.0.1`, the policy is strict but practical.

### Tests
- `tests/test_csp_header.py` — verifies CSP header presence and value on `/api/health` response

## General Security Principles

- **No third-party binaries**: All code is pure Python; no external binaries are downloaded or executed
- **No telemetry**: No external API calls, no usage reporting, no metrics sent off-system
- **Loopback only**: Server binds to `127.0.0.1` by default; `0.0.0.0` binding is explicitly warned against
- **Secrets never written to disk**: DEK (data encryption key) exists only in memory; all secrets are AES-256-GCM envelope encrypted before persisting to SQLite
- **Origin guard**: Middleware prevents DNS rebinding attacks; exempts valid service tokens and human JWTs (header-based auth, no cookies)
- **Service tokens**: M2M long-lived credentials that bypass idle-lock and origin guard (auth is header-based only)
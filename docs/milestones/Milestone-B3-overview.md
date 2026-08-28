# Milestone B3 — Health / Cooldown 交付總結

**狀態：✅ PASS｜pytest 50 項全 PASS（A 15 + B1 9 + QC 3 + B2 12 + B3 11），零迴歸**

## 核心修正：Health 由 stored field → derived 計算

舊版 `Key.health` 係 mutable stored field，導致 **cooldown 過期後仍顯 `RATE_LIMITED`（stale bug）**。
B3 改為 `Key.health_state(now)`，由 `enabled / cooldown_until / failure_count / success_count` 即時計出 →
cooldown 一過期即刻回到 HEALTHY/UNKNOWN，**唔使手動 reset**。

```python
def health_state(self, now=None) -> HealthState:
    if self.is_disabled():          return HealthState.DISABLED     # 401/403 → enabled=False
    if self.in_cooldown(now):       return HealthState.RATE_LIMITED  # 429 → cooldown_until>now
    if sc==0 and fc==0:             return HealthState.UNKNOWN       # 未用過
    if fc > 0:                      return HealthState.DEGRADED      # 有失敗但仍 active
    return HealthState.HEALTHY                                        # 用過且最近成功
```

## Deliverables

| 檔 | 改動 |
|---|---|
| `server/proxy/keypool.py` | `Key.health_state()` / `in_cooldown()` / `is_disabled()` / `to_health_dict()`（derived）；觀察欄 `cooldown_reason` / `last_error` / `last_error_at`；`mark_cooldown/mark_disabled/record_success/record_failure` 改為唔寫 stored health（`record_success` 重置 failure_count → 恢復 HEALTHY）；`resolve_cooldown_seconds()`（優先序）；`health_summary()` / `health_by_id()` |
| `server/config.py` | `COOLDOWN_BY_PROVIDER = {"openai": 60.0, "anthropic": 90.0}` |
| `server/proxy/engine.py` | `_apply_failure` 改用 `resolve_cooldown_seconds` + 傳 `reason`（rate_limited / auth_error / upstream error） |
| `server/main.py` | `GET /api/health`（session auth）返 `proxy_ready` + 每 key `to_health_dict()` |

## 守死嘅邊界（唔變）

1. KeyPool 唔知點解 request 失敗（只管 eligibility + global key state）
2. Key state ≠ Request retry state（Key 物件仍然無 `attempt/request_id`，invariant #2）
3. Provider adapter ≠ KeyRelay business logic（classifier 唔解析 provider JSON）

## 驗收（對應你嘅 B3 gate）

- `HealthState` 內部 enum，唔用 emoji（UI 才 map `HEALTH_EMOJI`）
- cooldown 由 429 觸發，唔當死 key（DISABLED 同 RATE_LIMITED 分開）
- cooldown 時長來源優先序：Retry-After → provider default → global default
- `health_summary()` 俾 **B4 壓測做斷言** + E2E 觀察（Key#1=rate_limited / Key#2=healthy）

## 下一步：B4（50 並發選擇正確性 + cooldown 無 race）

B4 靠 `health_state()` 斷言：5 keys / 50 同時 request，round-robin 接近 10/10/10/10/10；
key cooldown 中唔會被新 request 揀到。真正由「有 retry 邏輯」變「可用 Local AI Gateway」仲要等
**真實 Claude Code / OpenAI-compatible client E2E**（B Exit Gate）。

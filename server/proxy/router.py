"""KeyRelay Smart Router (Phase 2A) — 動態模型選擇 + 跨 Provider Fallback 決策。

設計原則：
- Router 只負責決策：(requested_model, task_type) → (selected_model, selected_key, provider)
- 執行層面（retry/fallover/selection）仍由 engine + RetryController + KeyPool 負責
- 三權分離不變：Router ≠ KeyPool.select() ≠ RetryController
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from typing import Optional

from .keypool import KeyPool, Key, HealthState, SelectionPolicy
from . import provider as P


# ============== Model Capability Registry ==============
# 每個 model 的能力標籤、成本估算（USD per 1K tokens）、上下文長度
# 用家可透過 config 覆蓋；這裡係內建預設
MODEL_CAPABILITIES = {
    # OpenAI
    "gpt-5": {"type": "chat", "input_cost": 0.0125, "output_cost": 0.05, "context": 128000, "providers": ["openai", "custom"]},
    "gpt-5-mini": {"type": "chat", "input_cost": 0.0025, "output_cost": 0.01, "context": 128000, "providers": ["openai", "custom"]},
    "gpt-5-nano": {"type": "chat", "input_cost": 0.000125, "output_cost": 0.0005, "context": 128000, "providers": ["openai", "custom"]},
    "gpt-4o": {"type": "chat", "input_cost": 0.005, "output_cost": 0.015, "context": 128000, "providers": ["openai", "custom"]},
    "gpt-4o-mini": {"type": "chat", "input_cost": 0.00015, "output_cost": 0.0006, "context": 128000, "providers": ["openai", "custom"]},
    "o1-preview": {"type": "reasoning", "input_cost": 0.015, "output_cost": 0.06, "context": 128000, "providers": ["openai"]},
    "o1-mini": {"type": "reasoning", "input_cost": 0.003, "output_cost": 0.012, "context": 128000, "providers": ["openai"]},
    "o3-mini": {"type": "reasoning", "input_cost": 0.0011, "output_cost": 0.0044, "context": 200000, "providers": ["openai", "custom"]},
    "o4-mini": {"type": "reasoning", "input_cost": 0.0011, "output_cost": 0.0044, "context": 200000, "providers": ["openai", "custom"]},
    # Anthropic
    "claude-sonnet-4-0": {"type": "chat", "input_cost": 0.003, "output_cost": 0.015, "context": 200000, "providers": ["anthropic"]},
    "claude-opus-4-0": {"type": "chat", "input_cost": 0.015, "output_cost": 0.075, "context": 200000, "providers": ["anthropic"]},
    "claude-3-5-sonnet-20241022": {"type": "chat", "input_cost": 0.003, "output_cost": 0.015, "context": 200000, "providers": ["anthropic"]},
    "claude-3-5-haiku": {"type": "chat", "input_cost": 0.0008, "output_cost": 0.004, "context": 200000, "providers": ["anthropic"]},
    "claude-3-opus": {"type": "chat", "input_cost": 0.015, "output_cost": 0.075, "context": 200000, "providers": ["anthropic"]},
    # Google
    "gemini-2.0-flash-exp": {"type": "chat", "input_cost": 0.0, "output_cost": 0.0, "context": 1000000, "providers": ["google"]},
    "gemini-2.0-flash": {"type": "chat", "input_cost": 0.0, "output_cost": 0.0, "context": 1000000, "providers": ["google"]},
    "gemini-1.5-pro": {"type": "chat", "input_cost": 0.00125, "output_cost": 0.005, "context": 1000000, "providers": ["google"]},
    "gemini-1.5-flash": {"type": "chat", "input_cost": 0.000075, "output_cost": 0.0003, "context": 1000000, "providers": ["google"]},
    # Custom (用家自行配置 pricing)
    "auto": {"type": "chat", "input_cost": 0.0, "output_cost": 0.0, "context": 0, "providers": []},
    # NVIDIA NIM（Phase 2.5-ext：endpoint discovery + pricing；USD/1K tokens，0.18/M = 0.00018/1K）
    "meta/llama-3.1-8b-instruct":         {"type": "chat", "input_cost": 0.00018, "output_cost": 0.00018, "context": 128000, "providers": ["openai", "custom"]},
    "meta/llama-3.1-70b-instruct":        {"type": "chat", "input_cost": 0.00088, "output_cost": 0.00088, "context": 128000, "providers": ["openai", "custom"]},
    "meta/llama-3.3-70b-instruct":        {"type": "chat", "input_cost": 0.00088, "output_cost": 0.00088, "context": 128000, "providers": ["openai", "custom"]},
    "nvidia/llama-3.1-nemotron-70b-instruct": {"type": "chat", "input_cost": 0.00088, "output_cost": 0.00088, "context": 128000, "providers": ["openai", "custom"]},
}


@dataclass
class RoutingDecision:
    """Router 決策結果。"""
    selected_model: str           # 實際會用的 model
    selected_key: Key             # 會用的 key
    provider: str                 # provider 名
    is_fallback: bool = False     # 是否為跨 provider fallback
    fallback_from: str = ""       # 原本嘅 model/provider
    resolved_from: str = ""       # virtual→real alias 解析來源（例如 "gpt-4"→"gpt-4o"）；空白=無解析
    reason: str = ""              # 決策理由（供 log/metrics 用）


# ============== Model Alias（virtual→real）==============
# virtual 名 → real 名；路由匹配同 capability/pricing 共用，單一 source of truth。
MODEL_ALIASES = {
    "gpt-4": "gpt-4o",
    "gpt-4-turbo": "gpt-4o",
    "claude-3.5-sonnet": "claude-3-5-sonnet-20241022",
    "claude-sonnet": "claude-sonnet-4-0",
    "gemini-pro": "gemini-1.5-pro",
    "gemini-flash": "gemini-1.5-flash",
}


def resolve_model_alias(model: str) -> str:
    """virtual→real：gpt-4 → gpt-4o；唔係 alias 就原樣返。"""
    return MODEL_ALIASES.get(model, model)


def model_match_candidates(model: str) -> set[str]:
    """路由匹配用：requested model + 佢嘅 alias（雙向）都當候選。

    例如 "gpt-4" → {"gpt-4", "gpt-4o"}；"gpt-4o" → {"gpt-4o", "gpt-4"}。
    咁樣 key 無論 advertise 虛擬名 ("gpt-4") 或 real 名 ("gpt-4o") 都會 match。
    """
    cands = {model, resolve_model_alias(model)}
    for virt, real in MODEL_ALIASES.items():
        if real == model:
            cands.add(virt)
    return cands


class Router:
    """智能路由器：根據 request 決定用邊個 model + key。"""

    def __init__(self, pool: KeyPool, policy: SelectionPolicy = SelectionPolicy.ROUND_ROBIN):
        self.pool = pool
        self.policy = policy
        # 可選：從 config 載入自訂 pricing（Phase 2C 會用到）

    def _get_capability(self, model: str) -> dict:
        """取得 model capability（支援 alias 解析）。"""
        # 直接匹配
        if model in MODEL_CAPABILITIES:
            return MODEL_CAPABILITIES[model]
        # 常見 alias（共用 module-level MODEL_ALIASES）
        real = resolve_model_alias(model)
        if real != model:
            return MODEL_CAPABILITIES.get(real, {})
        return {}

    def _filter_healthy_keys(self, provider: str = None) -> list[Key]:
        """取得所有 eligible key（enabled、不喺 cooldown）。
        
        包含 HEALTHY、DEGRADED、UNKNOWN（未試過都可以用）。
        只排除 DISABLED、RATE_LIMITED（cooldown 中）。
        """
        all_keys = self.pool.get_all_keys()
        eligible = []
        for k in all_keys:
            if provider and k.provider != provider:
                continue
            hs = k.health_state()
            if hs not in (HealthState.DISABLED, HealthState.RATE_LIMITED):
                eligible.append(k)
        return eligible

    def _keys_with_model(self, model: str, provider: str = None) -> list[Key]:
        """取得擁有指定 model 的 healthy key（支援 virtual→real alias 雙向匹配）。"""
        healthy = self._filter_healthy_keys(provider)
        cands = model_match_candidates(model)
        result = []
        for k in healthy:
            key_models = set(k.models or [])
            # wildcard "auto" / 精確名 / alias 目標 都當中
            if "auto" in key_models or cands.intersection(key_models):
                result.append(k)
        return result

    def select_model_and_key(
        self,
        requested_model: str,
        task_type: str = "chat",        # chat / reasoning / embedding
        preferred_provider: str = None,  # 用家指定 provider
        exclude_key_ids: set = None      # 已試過失敗的 key（fallback 用）
    ) -> RoutingDecision | None:
        """
        核心決策邏輯：
        1. explicit model + provider → 精確匹配 healthy key
        2. explicit model, no provider → 所有擁有該 model 的 healthy key，按 cost/latency 排序
        3. model=auto → 根據 task_type 選預設 model，再找 key
        4. fallback (exclude_key_ids 不空) → 跨 provider 同能力 model
        """
        exclude_key_ids = exclude_key_ids or set()

        # --- Step 1: 解析目標 model（含 virtual→real alias）---
        if requested_model == "auto":
            target_model = self._pick_default_model(task_type, preferred_provider)
            is_auto = True
        else:
            target_model = resolve_model_alias(requested_model)  # virtual→real
            is_auto = False
        # resolved_from：記低原本嘅 virtual 名（供 observability / metrics）
        resolved_from = "" if target_model == requested_model else requested_model

        # --- Step 2: 找擁有 target_model 的 healthy key ---
        candidates = self._keys_with_model(target_model, preferred_provider)
        # 過濾掉已排除的 key
        candidates = [k for k in candidates if k.id not in exclude_key_ids]

        if candidates:
            if self.policy == SelectionPolicy.COST:
                # 成本優先（舊預設）：按 cost → −priority → id
                def sort_key(k):
                    cap = self._get_capability(target_model)
                    cost = cap.get("input_cost", 0) + cap.get("output_cost", 0)
                    return (cost, -k.priority, k.id)
                candidates.sort(key=sort_key)
                selected = candidates[0]
                reason = "cost"
            else:
                # 其餘政策委派 KeyPool.select_sync（重用已測邏輯，符合三權分離）
                sel = self.pool.select_sync(self.policy, provider=preferred_provider, model=target_model)
                if sel is None:
                    # 全部冷卻等無 eligible → 退回 cost 排序揀第一條，避免 503
                    candidates.sort(key=lambda k: (
                        self._get_capability(target_model).get("input_cost", 0)
                        + self._get_capability(target_model).get("output_cost", 0),
                        -k.priority, k.id))
                    selected = candidates[0]
                    reason = "cost_fallback"
                else:
                    selected = sel.key
                    reason = sel.selection_reason
            return RoutingDecision(
                selected_model=target_model,
                selected_key=selected,
                provider=selected.provider,
                is_fallback=False,
                resolved_from=resolved_from,
                reason=f"{'auto_pick' if is_auto else 'exact_match'}/{reason}"
            )

        # --- Step 3: 無精確匹配 → 跨能力 fallback (Phase 2B) ---
        # 找同 task_type 的其他 model
        if not is_auto:
            alt_model = self._find_alternative_model(target_model, task_type, preferred_provider, exclude_key_ids)
            if alt_model:
                # Find the best key for the alternative model (don't filter by preferred_provider)
                alt_keys = self._keys_with_model(alt_model, None)
                if alt_keys:
                    sel = self.pool.select_sync(self.policy, provider=None, model=alt_model)
                    selected = sel.key if sel else alt_keys[0]
                    rsn = sel.selection_reason if sel else "first"
                    return RoutingDecision(
                        selected_model=alt_model,
                        selected_key=selected,
                        provider=selected.provider,
                        is_fallback=True,
                        fallback_from=f"{target_model}/{preferred_provider or 'any'}",
                        reason=f"fallback_to_{alt_model}/{rsn}"
                    )

        return None

    def _pick_default_model(self, task_type: str, preferred_provider: str = None) -> str:
        """model=auto 時選預設 model。優先：健康 key 數最多、成本最低的 model。

        Wildcard key（models=['auto']，即「呢條 key 服務任何 model」）唔可以喺統計
        階段被 skip：佢哋可能係唯一候選（hcnsec 兩條 anthropic key 都係 models=['auto']）。
        舊實作 skip 咗 'auto' → model_key_count 空 → 跌入硬編碼 fallback "gpt-4o-mini"，
        而上游根本無此 model → 503 "No available channel for model gpt-4o-mini"。
        正確做法：淨係得 wildcard key 時原樣送 'auto'，交畀上游自己派。
        """
        healthy = self._filter_healthy_keys(preferred_provider)
        if not healthy:
            return "gpt-4o-mini"  # fallback default

        # 統計每個 model 有幾個 healthy key
        model_key_count = {}
        wildcard_count = 0
        for k in healthy:
            for m in k.models or []:
                if m == "auto":
                    # wildcard key 唔係一個「具體 model」，但係有效候選（服務任何 model）
                    wildcard_count += 1
                    continue
                cap = self._get_capability(m)
                if cap.get("type") == task_type or task_type == "chat":
                    model_key_count[m] = model_key_count.get(m, 0) + 1

        if not model_key_count:
            # 淨係得 wildcard key → 交畀上游自己派（hcnsec / new-api 支援 model=auto）
            if wildcard_count > 0:
                return "auto"
            return "gpt-4o-mini"

        # 按 (key_count desc, cost asc) 排序
        def model_score(m):
            cap = self._get_capability(m)
            cost = cap.get("input_cost", 0) + cap.get("output_cost", 0)
            return (-model_key_count[m], cost)

        return sorted(model_key_count.keys(), key=model_score)[0]

    def _find_alternative_model(
        self,
        failed_model: str,
        task_type: str,
        preferred_provider: str,
        exclude_key_ids: set
    ) -> str | None:
        """找同 task_type、不同 provider 的替代 model（跨 provider fallback）。"""
        failed_cap = self._get_capability(failed_model)
        failed_providers = set(failed_cap.get("providers", []))

        # 收集所有 healthy key 的 model（不限 provider，這就是跨 provider 的意思）
        healthy = self._filter_healthy_keys(None)  # 不限 provider
        alt_models = set()
        for k in healthy:
            if k.id in exclude_key_ids:
                continue
            for m in k.models or []:
                if m == "auto" or m == failed_model:
                    continue
                cap = self._get_capability(m)
                if cap.get("type") == task_type:
                    # 確保是不同 provider（真正跨 provider）
                    providers = set(cap.get("providers", []))
                    if providers and not providers.issubset(failed_providers):
                        alt_models.add(m)

        if not alt_models:
            return None

        # 按成本排序
        def cost_key(m):
            cap = self._get_capability(m)
            return cap.get("input_cost", 0) + cap.get("output_cost", 0)

        return sorted(alt_models, key=cost_key)[0]

    def get_available_models(self) -> list[dict]:
        """供 /v1/models 用：聚合所有 healthy key 的 model。

        auto 通配 key（models=['auto']）可以服務「任何 model」→ 貢獻已知 universe 入面嘅
        所有 model，等 Claude Code 靠 /v1/models 發現得返可用 model（原本 skip 'auto'
        → auto key 完全唔見喺 /v1/models）。若無任何 concrete model（得 auto key 單孖），
        就貢獻 MODEL_CAPABILITIES 全目錄，等 CC 都有嘢可以揀。
        """
        healthy = self._filter_healthy_keys()
        models: dict[str, dict] = {}
        for k in healthy:
            for m in k.models or []:
                if m == "auto":
                    continue
                if m not in models:
                    cap = self._get_capability(m)
                    models[m] = {
                        "id": m,
                        "object": "model",
                        "provider": k.provider,
                        "owned_by": "keyvault",
                        "capabilities": {
                            "type": cap.get("type", "chat"),
                            "context": cap.get("context", 0),
                        }
                    }
        # auto 通配 key：貢獻已知 universe（任何 model 都服務到）
        auto_keys = [k for k in healthy if "auto" in (k.models or [])]
        if auto_keys:
            universe = list(models.keys()) or list(MODEL_CAPABILITIES.keys())
            for m in universe:
                if m in models:
                    continue
                cap = self._get_capability(m)
                prov = (cap.get("providers") or ["keyvault"])[0] if cap else "keyvault"
                models[m] = {
                    "id": m,
                    "object": "model",
                    "provider": prov,
                    "owned_by": "keyvault",
                    "capabilities": {
                        "type": cap.get("type", "chat"),
                        "context": cap.get("context", 0),
                    }
                }
        return list(models.values())


def pricing_for(model: str) -> tuple[float, float]:
    """返 (input_cost, output_cost) per 1K tokens（USD）。查唔到 → (0.0, 0.0)。"""
    cap = MODEL_CAPABILITIES.get(model)
    if not cap:
        return (0.0, 0.0)
    return (float(cap.get("input_cost", 0.0)), float(cap.get("output_cost", 0.0)))


# Per-credential pricing override（discover 後 user 喺 UI 改 or 由 discovered pricing 填）。
# engine._cost_for_cred() 查表會先用 per-cred override，miss → fallback pricing_for()。
# shape：{cred_id_or_name: {model_id: {"input": 0.005, "output": 0.015}}}
_CRED_PRICING: dict[str, dict[str, dict[str, float]]] = {}


def set_cred_pricing(key: str, pricing: dict) -> None:
    """設定單條 credential 嘅 pricing override。key 建議用 cred_id string。
    pricing shape：{model_id: {"input": float, "output": float}}
    設空 dict = 清返 override。
    """
    if not pricing:
        _CRED_PRICING.pop(key, None)
    else:
        _CRED_PRICING[key] = pricing


def clear_all_cred_pricing() -> None:
    _CRED_PRICING.clear()


def pricing_for_cred(cred_key: str, model: str) -> tuple[float, float]:
    """per-cred override first, fallback pricing_for()。"""
    p = _CRED_PRICING.get(cred_key, {})
    o = p.get(model)
    if isinstance(o, dict):
        return (float(o.get("input", 0.0)), float(o.get("output", 0.0)))
    return pricing_for(model)


def estimate_cost_cred(cred_key: str, model: str, prompt_tokens: int, completion_tokens: int) -> float:
    i, o = pricing_for_cred(cred_key, model)
    return (prompt_tokens / 1000.0) * i + (completion_tokens / 1000.0) * o


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """估算一次 request 嘅 cost（USD）。"""
    i, o = pricing_for(model)
    return (prompt_tokens / 1000.0) * i + (completion_tokens / 1000.0) * o


# Module-level 單例（engine 初始化時建立）
router: Optional[Router] = None


def init_router(pool: KeyPool) -> Router:
    global router
    router = Router(pool)
    return router


def get_router() -> Router | None:
    return router
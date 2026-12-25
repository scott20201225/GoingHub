# -*- coding: utf-8 -*-
"""wb_model_fallback.py — 模型 6004 逐级降级链与限流映射（stdlib only）。

当某个模型触发上游 code 6004（额度用满）或整池模型冷却时，网关可在同次
请求内按配置逐级回退到备选模型（默认关闭，最多 3 跳）：
  - 手工映射链优先（``chains: {model: [fallback_1, fallback_2, ...]}``）；
  - 可选自动回退（``auto_chain: true``）：先尝试可用免费模型，再回退其余可
    用付费模型；
  - 过滤非实际可调用的类别别名（如 ``auto``、``deep-model`` 等）与已尝
    试过的模型，杜绝循环降级。
"""

MAX_FALLBACK_HOPS = 3
MAX_CHAINS = 100
MAX_CHAIN_LENGTH = 8

NON_CALLABLE_ALIASES = frozenset((
    "auto",
    "auto-chat",
    "deep-model",
    "balanced-model",
    "fast-model",
    "primary-model",
    "default-model",
))


def is_callable_model(model_id):
    """Return True if model_id names a concrete callable upstream model."""
    s = str(model_id or "").strip()
    if not s:
        return False
    return s.lower() not in NON_CALLABLE_ALIASES


def _normalize_target_list(src, targets):
    out = []
    seen = {src, src.lower()}
    for item in targets or ():
        mid = str(item or "").strip()
        if not mid or not is_callable_model(mid):
            continue
        low = mid.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(mid)
        if len(out) >= MAX_CHAIN_LENGTH:
            break
    return out


def normalize_chains(raw):
    """Normalize stored fallback chains mapping `{source: [targets]}`."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            continue
        src = key.strip()
        if not src or not is_callable_model(src):
            continue
        if isinstance(val, str):
            parts = [p.strip() for p in val.replace("，", ",").split(",")]
        elif isinstance(val, (list, tuple)):
            parts = val
        else:
            continue
        targets = _normalize_target_list(src, parts)
        if targets:
            out[src] = targets
        if len(out) >= MAX_CHAINS:
            break
    return out


def validate_config_patch(raw):
    """Validate an incoming `model_fallback` patch dict for `/settings/save`."""
    if not isinstance(raw, dict):
        raise ValueError("model_fallback must be an object")
    patch = {}
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ValueError("model_fallback.enabled must be true or false")
        patch["enabled"] = raw["enabled"]
    if "auto_chain" in raw:
        if not isinstance(raw["auto_chain"], bool):
            raise ValueError("model_fallback.auto_chain must be true or false")
        patch["auto_chain"] = raw["auto_chain"]
    if "chains" in raw:
        chains_raw = raw["chains"]
        if not isinstance(chains_raw, dict):
            raise ValueError("model_fallback.chains must be an object mapping model -> list")
        if len(chains_raw) > MAX_CHAINS:
            raise ValueError(
                "model_fallback.chains cannot define more than %d entries" % MAX_CHAINS
            )
        cleaned = {}
        seen_lower = set()
        for src_raw, targets_raw in chains_raw.items():
            if not isinstance(src_raw, str) or not src_raw.strip():
                raise ValueError("model_fallback.chains keys must be non-empty strings")
            src = src_raw.strip()
            if not is_callable_model(src):
                raise ValueError(
                    "model_fallback source '%s' is not a callable model" % src
                )
            if not isinstance(targets_raw, list):
                raise ValueError(
                    "model_fallback.chains[%r] must be a list of model ids" % src
                )
            if len(targets_raw) > MAX_CHAIN_LENGTH:
                raise ValueError(
                    "model_fallback.chains[%r] cannot exceed %d fallback models"
                    % (src, MAX_CHAIN_LENGTH)
                )
            for item in targets_raw:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(
                        "model_fallback.chains[%r] contains an invalid model entry" % src
                    )
            targets = _normalize_target_list(src, targets_raw)
            if targets:
                if src.lower() in seen_lower:
                    raise ValueError(
                        "model_fallback.chains keys must be unique ignoring case: '%s'" % src
                    )
                seen_lower.add(src.lower())
                cleaned[src] = targets
        patch["chains"] = cleaned
    return patch


def resolve_candidates(model, chains, auto_chain=False, available_models=None,
                       free_models=None, visited=None):
    """Return ordered fallback candidates for `model`, excluding `visited` and aliases."""
    cur = str(model or "").strip()
    visited_lower = {str(m or "").strip().lower() for m in (visited or ()) if str(m or "").strip()}
    if cur:
        visited_lower.add(cur.lower())

    out = []
    seen = set(visited_lower)

    def _add(candidate):
        mid = str(candidate or "").strip()
        if not mid or not is_callable_model(mid):
            return
        low = mid.lower()
        if low in seen:
            return
        seen.add(low)
        out.append(mid)

    chains = chains if isinstance(chains, dict) else {}
    manual = chains.get(cur)
    if manual is None and cur:
        cur_low = cur.lower()
        for k, v in chains.items():
            if str(k or "").strip().lower() == cur_low:
                manual = v
                break
    for item in manual or ():
        _add(item)

    if auto_chain:
        for item in free_models or ():
            _add(item)
        for item in available_models or ():
            _add(item)

    return out

# -*- coding: utf-8 -*-
"""wb_realm_fallback.py — 出口间限流回退（默认关闭，stdlib only）。

原版只有「国际版 → 国内版」一条单向回退。这里把回退扩成可配置的出口链，
例如 ``cn>codearts,codearts>cn``：当前出口整池限流/无可用账号时，按链尝试
下一个出口，并用统一模型表（unified_models）把对外模型名解析成目标出口的
真实 id；没有统一映射时只在目标出口确实能服务同名模型时才尝试。

默认空链 = 完全关闭：所有调用逐字节走原路径。
"""
import os
import re
import sys
import threading
import time

MAX_CHAIN_ENTRIES = 8
MAX_CHAIN_LEN = 200
_REALMS = ("intl", "cn", "codearts")
_SUFFIX_RE = re.compile(r"-\d{3,5}$")
_lock = threading.Lock()
_cache = {"key": None, "value": {}, "at": 0.0}
_CACHE_TTL = 5.0


def _existing_proxy():
    """Return the already-loaded gateway module without importing a duplicate."""
    main = sys.modules.get("__main__")
    if (main is not None
            and hasattr(main, "open_upstream_with_fallback")
            and hasattr(main, "ACCOUNTS_DIR")):
        return main
    return sys.modules.get("wb_proxy")


def log(message):
    try:
        module = _existing_proxy()
        if module is not None:
            module.log(message)
    except Exception:
        pass


def parse_chain(raw):
    """``"cn>codearts,codearts>cn"`` -> ``{"cn": ["codearts"], "codearts": ["cn"]}``。"""
    out = {}
    text = str(raw or "").strip()
    if not text or len(text) > MAX_CHAIN_LEN:
        return out
    for part in text.replace("，", ",").split(","):
        part = part.strip()
        if not part or ">" not in part:
            continue
        source, _, target = part.partition(">")
        source, target = source.strip().lower(), target.strip().lower()
        if source not in _REALMS or target not in _REALMS or source == target:
            continue
        bucket = out.setdefault(source, [])
        if target not in bucket:
            bucket.append(target)
        if len(out) >= MAX_CHAIN_ENTRIES:
            break
    return out


def _accounts_dir(accounts_dir=None):
    if accounts_dir:
        return accounts_dir
    env = os.environ.get("ACCOUNTS_DIR")
    if env:
        return env
    proxy = _existing_proxy()
    return getattr(proxy, "ACCOUNTS_DIR", None) if proxy is not None else None


def _settings_file(accounts_dir):
    import wb_settings
    directory = _accounts_dir(accounts_dir)
    if not directory:
        return None
    try:
        return wb_settings.settings_path(directory)
    except Exception:
        return None


def chain(accounts_dir=None):
    """当前回退链（settings.json 的 ``realm_fallback_chain``，按 mtime/size 缓存）。"""
    directory = _accounts_dir(accounts_dir)
    path = _settings_file(directory)
    if not path:
        return {}
    now = time.monotonic()
    try:
        info = os.stat(path)
        key = (path, info.st_mtime, info.st_size)
    except OSError:
        key = (path, None, None)
    with _lock:
        if _cache["key"] == key and (now - _cache["at"]) < _CACHE_TTL:
            return _cache["value"]
    value = {}
    if key[1] is not None and directory:
        try:
            import wb_settings
            value = parse_chain(wb_settings.load(directory)
                                .get("realm_fallback_chain"))
        except Exception:
            value = {}
    with _lock:
        _cache.update({"key": key, "value": value, "at": now})
    return value


def reset_cache():
    with _lock:
        _cache.update({"key": None, "value": {}, "at": 0.0})


def enabled(accounts_dir=None):
    return bool(chain(accounts_dir))


def key_is_preference(accounts_dir=None):
    try:
        import wb_settings
        return wb_settings.realm_fallback_key_is_preference(_accounts_dir(accounts_dir))
    except Exception:
        return False


def allow_fallback(explicit):
    """回退开关：默认沿用原语义（显式指定就不回退）；链路开启且 Key 绑定
    被设为「偏好」时，Key 绑定不再阻止回退。"""
    if explicit and not (enabled() and key_is_preference()):
        return False
    return True


def targets(realm, accounts_dir=None):
    return list(chain(accounts_dir).get(str(realm or "").lower(), ()))


def _proxy():
    module = _existing_proxy()
    if module is not None:
        return module
    import wb_proxy as module  # noqa: F401
    return module


def serves(realm, model, allowed=None):
    """目标出口此刻能否服务这个 id（不占名额）。"""
    proxy = _proxy()
    if realm == "codearts":
        codearts = proxy.wb_codearts
        try:
            config = codearts.load_config(proxy.ACCOUNTS_DIR)
            if not codearts.configured_config(config):
                return False
            pool = codearts.pool_for(config["accounts_dir"])
            return pool.pick(model, allowed_accounts=allowed) is not None
        except Exception:
            return False
    try:
        texts, _media = proxy._ensure_pools()
    except Exception:
        return False
    if texts is None:
        return False
    try:
        return texts.count_ready(realm=realm, model=model, allowed=allowed) > 0
    except Exception:
        return False


def allow_fallback_for(handler):
    """按 handler 的显式出口判定回退；测试桩没有 _request_realm 时按非显式处理。"""
    getter = getattr(handler, "_request_realm", None)
    explicit = ""
    if callable(getter):
        try:
            explicit = getter()
        except Exception:
            explicit = ""
    return allow_fallback(bool(explicit))


def model_for(model, target_realm, allowed=None):
    """目标出口要用的模型 id；空串表示「没把握是同款」。"""
    model = str(model or "").strip()
    if not model:
        return ""
    candidates = []
    try:
        import wb_settings
        mapped = wb_settings.resolve_unified_model(
            model, target_realm, _accounts_dir())
        if mapped and mapped != model:
            candidates.append(mapped)
    except Exception:
        pass
    candidates.append(model)
    stripped = _SUFFIX_RE.sub("", model)
    if stripped != model:
        candidates.append(stripped)
    seen = set()
    for candidate in candidates:
        low = candidate.lower()
        if low in seen:
            continue
        seen.add(low)
        if serves(target_realm, candidate, allowed):
            return candidate
    return ""


def retryable(exc):
    """换个出口可能就好了的失败；其余（参数错、证书错、内容被拒）不换。"""
    proxy = _proxy()
    codearts = proxy.wb_codearts
    if isinstance(exc, proxy.RateLimited):
        return True
    if isinstance(exc, (codearts.CodeArtsBusy, codearts.CodeArtsUnavailable)):
        return True
    if isinstance(exc, codearts.CodeArtsUpstreamError):
        status = int(getattr(exc, "status", 0) or 0)
        return status == 429 or str(getattr(exc, "code", "") or "") == "CREDIT_EXHAUSTED"
    return isinstance(exc, RuntimeError) and str(exc).startswith("no usable account")


def _open_codearts(payload, session_key, allowed):
    proxy = _proxy()
    codearts = proxy.wb_codearts
    config = codearts.load_config(proxy.ACCOUNTS_DIR)
    if not codearts.configured_config(config):
        raise codearts.CodeArtsBadRequest(
            "CodeArts 出口未启用：请到设置页打开「启用 CodeArts 出口」。")
    body = codearts.build_chat_body(payload, session_key)
    stream, account, _used = codearts.open_chat(
        config, body, session_key, allowed_accounts=allowed)
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    return stream, account, effort


def open_cross_upstream(payload, session_key=None, target_realm=None,
                        allow_realm_fallback=True, allowed_accounts=None,
                        primary_opener=None, **kwargs):
    """按出口链依次尝试；返回 ``(stream, account, effort, served_realm)``。

    ``primary_opener`` 交给调用方传自己的原始开流函数（例如
    ``Handler._open_codearts_chat``），保证关闭回退时行为与改动前逐字节一致，
    也让只 mock 了该方法的既有测试继续成立。
    """
    proxy = _proxy()
    requested = str((payload or {}).get("model") or "")
    realm = target_realm or proxy.detect_model_realm(requested) or proxy.CURRENT_REALM
    if not enabled():
        if realm == "codearts":
            if primary_opener is not None:
                stream, account, _billed, effort = primary_opener()
                return stream, account, effort, "codearts"
            stream, account, effort = _open_codearts(payload, session_key, allowed_accounts)
            return stream, account, effort, "codearts"
        stream, account, effort = proxy.open_upstream_with_fallback(
            payload, session_key=session_key, target_realm=realm,
            allow_realm_fallback=allow_realm_fallback, **kwargs)
        return stream, account, effort, str(getattr(account, "realm", "") or realm)
    plan = [realm]
    if allow_realm_fallback:
        for target in targets(realm):
            if target not in plan:
                plan.append(target)
    error = None
    for index, target in enumerate(plan):
        model = requested if index == 0 else model_for(requested, target, allowed_accounts)
        if index and not model:
            log("[realm-fallback] 跳过 %s：没有 %r 的对等模型" % (target, requested))
            continue
        body = payload if model == requested else dict(payload, model=model)
        try:
            if target == "codearts" and index == 0 and primary_opener is not None:
                stream, account, _billed, effort = primary_opener()
            elif target == "codearts":
                stream, account, effort = _open_codearts(body, session_key, allowed_accounts)
            else:
                stream, account, effort = proxy.open_upstream_with_fallback(
                    body, session_key=session_key, target_realm=target,
                    allow_realm_fallback=False, **kwargs)
            served = ("codearts" if target == "codearts"
                      else str(getattr(account, "realm", "") or target))
            if index:
                log("[realm-fallback] %s 限流，已改走 %s（%s → %s）"
                    % (realm, served, requested or "-", model))
            return stream, account, effort, served
        except Exception as exc:
            if not retryable(exc):
                raise
            error = exc
    if error is not None:
        raise error
    raise RuntimeError("no usable account for %s" % (requested or "?"))

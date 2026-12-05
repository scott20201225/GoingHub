# -*- coding: utf-8 -*-
"""wb_stats_alias.py — 统计层的模型别名归并（默认关闭，stdlib only）。

同一个上游模型在不同目录里可能带着不同的 id（例如 CodeArts 的
``deepseek-v4.1-flash-1017`` 与 WB 的 ``deepseek-v4.1-flash``）。这里只在
**统计折叠**时把别名归到主 id：请求路由、日志行、原始流水一律不动。

表来自 ``settings.json`` 的 ``stats_model_aliases``（``{别名: 主 id}``，键按
小写匹配），默认空表 = 逐字节保持原行为。
"""
import os
import sys
import threading
import time

MAX_ALIASES = 200
MAX_NAME_LEN = 200
_CACHE_TTL = 5.0

_lock = threading.Lock()
_cache = {"key": None, "value": {}, "at": 0.0}


def normalize_aliases(raw):
    """归一化为 ``{小写别名: 主 id}``；坏条目直接忽略。"""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        alias = key.strip().lower()
        target = value.strip()
        if not alias or not target:
            continue
        if len(alias) > MAX_NAME_LEN or len(target) > MAX_NAME_LEN:
            continue
        out[alias] = target
        if len(out) >= MAX_ALIASES:
            break
    return out


def _existing_proxy():
    """Return the already-loaded gateway module without importing a duplicate."""
    main = sys.modules.get("__main__")
    if (main is not None
            and hasattr(main, "open_upstream_with_fallback")
            and hasattr(main, "ACCOUNTS_DIR")):
        return main
    return sys.modules.get("wb_proxy")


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


def aliases(accounts_dir=None):
    """当前别名表（按 settings.json 的 mtime/size 缓存，5 秒 TTL 兜底）。"""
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
            value = normalize_aliases(
                wb_settings.load(directory).get("stats_model_aliases"))
        except Exception:
            value = {}
    with _lock:
        _cache.update({"key": key, "value": value, "at": now})
    return value


def canonical(model, accounts_dir=None):
    """把模型 id 归并到主 id（仅统计用）；表为空时原样返回。"""
    if not model:
        return model
    table = aliases(accounts_dir)
    if not table:
        return model
    return table.get(str(model).strip().lower(), model)


def reset_cache():
    """测试用：清掉缓存。"""
    with _lock:
        _cache.update({"key": None, "value": {}, "at": 0.0})

# -*- coding: utf-8 -*-
"""wb_stats_alias.py — 统计层的模型别名归并（默认关闭，stdlib only）。

同一个上游模型在不同目录里可能带着不同的 id（例如 CodeArts 的
``deepseek-v4.1-flash-1017`` 与 WB 的 ``deepseek-v4.1-flash``）。这里只在
**统计折叠**时把别名归到主 id：请求路由、日志行、原始流水一律不动。

表来自 ``settings.json`` 的 ``stats_model_aliases``（``{别名: 主 id}``，键按
小写匹配），默认空表 = 逐字节保持原行为。
"""
import os

from wb_gateway_runtime import resolve_accounts_dir as _accounts_dir

MAX_ALIASES = 200
MAX_NAME_LEN = 200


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


def aliases(accounts_dir=None):
    """当前目录的别名表；复用 settings.json 的解析缓存，不另设 TTL。"""
    import wb_settings
    directory = _accounts_dir(accounts_dir)
    return wb_settings.stats_model_aliases(directory) if directory else {}


def canonical(model, accounts_dir=None, *, table=None):
    """仅统计用。扫描须传入已读的 table（空表也不再读设置）。"""
    if not model:
        return model
    if table is None:
        table = aliases(accounts_dir)
    if not table:
        return model
    return table.get(str(model).strip().lower(), model)

def generation(accounts_dir=None):
    """Settings stamp: changes whenever settings.json changes."""
    import wb_settings
    directory = _accounts_dir(accounts_dir)
    if not directory:
        return (None, None)
    try:
        info = os.stat(wb_settings.settings_path(directory))
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return (None, None)


def reset_cache():
    """Kept for callers that used to clear a TTL cache."""
    pass

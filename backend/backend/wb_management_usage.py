"""Usage reporting, retention, pricing and catalog administration.

The proxy supplies live application state explicitly; this module never imports the launcher.
"""

from datetime import date
import math
import re
import threading
import time

import wb_pricing
import wb_settings
import wb_time
import wb_usage_io


def get_usage_retention(app, handler):
    if not handler._panel_ok():
        return handler._error(401, "panel password required", "invalid_request_error")
    return handler._json(200, {
        "ok": True,
        "usage": wb_settings.usage_config(app.ACCOUNTS_DIR),
        "disk": wb_usage_io.usage_disk_bytes(app.USAGE_LOG),
    })


def post_usage_prune(app, handler):
    payload = handler._payload_or_error()
    if payload is None:
        return
    if not isinstance(payload, dict):
        return handler._error(400, "request body must be a JSON object", "invalid_request_error")
    cfg = wb_settings.usage_config(app.ACCOUNTS_DIR)
    patch = {}
    for key in ("retention_days", "retention_max_rows"):
        if key in payload and payload[key] is not None:
            patch[key] = payload[key]
    if patch:
        try:
            patch = wb_settings.validate_usage_patch(patch)
        except ValueError as exc:
            return handler._error(400, str(exc), "invalid_request_error")
    days = patch.get("retention_days", cfg["retention_days"])
    rows = patch.get("retention_max_rows", cfg["retention_max_rows"])
    if days <= 0 and rows <= 0:
        return handler._error(
            400,
            "请先设置保留天数或最大条数（至少一项大于 0）",
            "invalid_request_error",
        )
    try:
        res = app.prune_usage_history(keep_days=days, keep_rows=rows)
    except Exception as exc:
        return handler._error(500, "prune failed: %s" % exc, "server_error")
    return handler._json(200, res)


def get_model_credit_trend(app, handler, query):
    if not handler._authorized():
        return
    realm = (query.get("realm") or [app.CURRENT_REALM])[0]
    period, since, until = app.range_query(query)
    try:
        if realm not in ("intl", "cn", "codearts", "raccoon", "all"):
            raise ValueError
        if period is None:
            days = int((query.get("days") or ["14"])[0])
            if days not in app._MODEL_CREDIT_TREND_DAYS:
                raise ValueError
            bounds = {"days": days}
        else:
            if period not in app._USAGE_BOARD_RANGES:
                raise ValueError
            lo, hi = app._usage_board_window(period, since, until, time.time())
            for value in (lo, hi):
                if value is not None:
                    date.fromisoformat(wb_time.day_key(value))
            bounds = {"since": lo, "until": hi, "rolling": period in ("d3", "d30")}
    except (ValueError, OverflowError, OSError):
        return handler._error(400, "Invalid credit trend range or realm", "invalid_request_error")
    try:
        result = app.model_credit_trend(realm, **bounds)
    except Exception as exc:
        app.log("model credit trend read failed: %s" % type(exc).__name__, level="WARN")
        return handler._error(500, "Could not read model credit trend", "server_error")
    return handler._json_panel(200, result)


def get_usage_board(app, handler, query):
    if not handler._authorized():
        return
    if app.USAGE_BOARD is None:
        return handler._error(503, "Usage dashboard is starting", "server_error")
    period, since, until = app.range_query(query)
    period = period if period in app._USAGE_BOARD_RANGES else "today"
    if period != "custom":
        since = until = None
    else:
        since, until = app.range_window(period, since, until)
        if any(value is not None and (not math.isfinite(value) or value > 253402300799)
               for value in (since, until)):
            return handler._error(400, "Invalid usage range", "invalid_request_error")
    closed = period == "custom" and until is not None and until <= time.time()
    req_realm = (query.get("realm") or [None])[0] or handler.headers.get("X-Realm") or "all"
    if req_realm not in ("intl", "cn", "codearts", "raccoon", "all"):
        req_realm = "all"
    return handler._json_panel(200, app.USAGE_BOARD.request(
        (period, since, until, req_realm, app._pricing_stats_key(app._pricing_inputs())),
        (query.get("rev") or [None])[0],
        (query.get("matrix_rev") or [None])[0],
        preview_revision=(query.get("preview_rev") or [None])[0],
        closed=closed, force=query.get("refresh") == ["1"], wait=.065))


def get_usage_by_account(app, handler):
    if not handler._authorized():
        return
    return handler._json_cached_panel(200,
                             lambda: {
                                 "accounts": app.usage_by_account(),
                                 "today": app.usage_today_by_account(),
                             },
                             app.usage_by_account_etag)


def get_usage_timeseries(app, handler, query):
    if not handler._authorized():
        return
    req_realm = (query.get('realm', [None])[0]
                 or handler.headers.get('X-Realm') or app.CURRENT_REALM)
    req_range, req_since, req_until = app.range_query(query)
    bucket = (query.get("bucket") or [None])[0]
    try:
        bucket_seconds = int(bucket) if bucket else None
    except (TypeError, ValueError):
        bucket_seconds = None
    return handler._json_cached_panel(
        200,
        lambda: app.usage_timeseries(realm=req_realm, range=req_range,
                                 since=req_since, until=req_until,
                                 bucket_seconds=bucket_seconds),
        lambda: app.usage_timeseries_etag(realm=req_realm, range=req_range,
                                      since=req_since, until=req_until,
                                      bucket_seconds=bucket_seconds))


def get_usage_perf(app, handler, query):
    if not handler._authorized():
        return
    try:
        sample = max(10, min(20000, int((query.get("sample") or ["5000"])[0])))
    except ValueError:
        sample = 5000
    req_realm = query.get('realm', [None])[0] or handler.headers.get('X-Realm') or app.CURRENT_REALM
    req_range, req_since, req_until = app.range_query(query)
    return handler._json_cached_panel(
        200,
        lambda: app.perf_stats(sample, realm=req_realm, range=req_range,
                           since=req_since, until=req_until),
        lambda: app.perf_stats_etag(sample, realm=req_realm, range=req_range,
                                since=req_since, until=req_until))


def get_pricing(app, handler):
    if not handler._authorized():
        return
    if app.PRICING:
        return handler._json(200, app.PRICING.status())
    return handler._json(200, {
        "interval_minutes": 0.0, "enabled": False, "running": False,
        "master_enabled": wb_settings.pricing_enabled(app.ACCOUNTS_DIR),
        "policies": 0, "models": 0, "current": {}, "logs": [],
        "gaps": [], "gap_summary": {"total": 0, "or_missing": 0,
                                    "variant_unmatched": 0, "aliases": 0,
                                    "variants_enabled":
                                        wb_settings.pricing_variant_inherit(app.ACCOUNTS_DIR)},
        "variant_inherit": wb_settings.pricing_variant_inherit(app.ACCOUNTS_DIR),
        "overrides_file": wb_pricing.overrides_path(),
        "policies_file": wb_pricing.policies_path(),
        "timeline": wb_pricing.timeline_path(), "msg": "未运行",
    })


def pricing_refresh(app, handler, payload):
    # Fetching takes tens of seconds, so it runs on its own thread and the
    # panel polls /pricing for the outcome.
    if not app.PRICING:
        return handler._json(200, {"ok": False, "msg": "价格刷新未运行"})
    if not wb_settings.pricing_enabled(app.ACCOUNTS_DIR):
        return handler._json(200, {"ok": False, "msg": "价估算已关闭，请先启用"})
    threading.Thread(target=app.PRICING.run_once, daemon=True,
                     name="price-refresh-manual").start()
    out = app.PRICING.status()
    out["ok"] = True
    out["msg"] = "已开始抓取，稍候刷新查看结果"
    return handler._json(200, out)


def catalog_refresh(app, handler, payload):
    """面板「刷新模型清单」：强制向上游拉一次指定版本的目录。

    版本（realm）由面板显式传当前视图的 intl/cn：每个版本只用自己的
    代表账号与该版本的端点，绝不跨区。拉取同步执行（通常 1~3 秒；
    上游丢包时两次 10s 尝试封顶），同一版本有 30s 冷却；无论成败都
    以 200 + ok 标志回答，msg 给面板直接展示（与 /pricing/refresh
    同一条面板惯例）。
    """
    realm = str((payload or {}).get("realm") or "").strip().lower()
    return handler._json(200, app.refresh_catalog(realm))


def pricing_mapping(app, handler, payload):
    """面板手填一条「hub 模型 → OpenRouter id」映射。

    写进 usage/pricing-overrides.json（运行期覆盖，不改源码里的
    OVERRIDES，也不随镜像升级丢失），随后立刻触发一次取价，让这条映射
    在几秒内生效。or_id 为空表示删除该映射。写入只认形状像 OpenRouter
    id 的值，并在快照里有该条目时予以确认（没有也接受，但要如实说明，
    因为上游随时可能刚上架而本地清单还没刷新）。
    """
    if app.PRICING is None:
        return handler._json(200, {"ok": False, "msg": "价格刷新未运行"})
    if not wb_settings.pricing_enabled(app.ACCOUNTS_DIR):
        return handler._json(200, {"ok": False, "msg": "价估算已关闭，请先启用"})
    model = str(payload.get("model") or "").strip()
    or_id = str(payload.get("or_id") or "").strip()
    if not model:
        return handler._error(400, "model is required", "invalid_request_error")
    if or_id and not re.match(r"^[A-Za-z0-9._\-]+/[A-Za-z0-9._\-:]+$", or_id):
        return handler._error(400, "or_id must look like 'vendor/model'",
                           "invalid_request_error")
    or_models, _by_norm = wb_pricing.live_index()
    known = bool(or_id) and or_id in (or_models or {})
    wb_pricing.save_runtime_override(model, or_id)
    app.PRICING.invalidate_gaps()
    threading.Thread(target=app.PRICING.run_once, daemon=True,
                     name="price-refresh-mapping").start()
    if not or_id:
        msg = "已删除 %s 的手填映射，下次取价起按自动匹配" % model
    elif known:
        msg = "已记录 %s → %s，正在重新取价" % (model, or_id)
    else:
        msg = ("已记录 %s → %s；本次快照里还没看到该条目，"
               "取价后仍可能显示未定价" % (model, or_id))
    app.add_log_entry("[定价] 面板手填映射：%s → %s%s"
                  % (model, or_id or "(清除)",
                     "" if (known or not or_id) else "（快照暂无此条目）"),
                  tag="pricing")
    return handler._json(200, {"ok": True, "model": model, "or_id": or_id,
                            "known": known, "msg": msg})

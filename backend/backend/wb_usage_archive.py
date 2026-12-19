"""Archiving, pruning and dashboard rollups. See wb_proxy for runtime composition."""

from wb_usage_board import UsageBoard
import bisect
import math
import os
import sys
import threading
import time
import wb_board_rollups
import wb_ledger
import wb_pricing
import wb_settings
import wb_usage_io


def initialize(runtime):
    global app
    app = runtime
    app.USAGE_BOARD = None
    app._BOARD_SCAN_BYTES = 1024 * 1024
    app._ARCHIVE_ROLLUP_VERSION = 1
    app._archive_rollup_lock = threading.Lock()
    app._last_auto_prune_at = 0.0
    app._AUTO_PRUNE_INTERVAL_SECONDS = 6 * 3600


def _build_key_rows(key_map, realm=None):
    """Merge observed per-key traffic with the configured key roster.

    Every key the panel can still see gets a row even with no traffic in the
    window: a key that was used yesterday and not today is a fact about
    today's spend, and dropping it would read as "the key is gone". A key that
    is disabled *and* idle in this window is dropped, because that row says
    nothing about the selected range.

    The reverse direction matters just as much: an id seen in the log that the
    roster does not know still gets a row, so the per-key table always adds up
    to the per-account table. Those are folded into a single row - ids that
    cannot be named are an anomaly, not a dimension worth splitting.
    """
    key_map = key_map or {}
    rows = {}

    def empty_row(k_id, name, declared_realm, enabled, source):
        return {
            "key": k_id,
            "name": name,
            "realm": declared_realm,
            "enabled": enabled,
            "source": source,
            "window": app._new_analytics_stat(),
            "all_time": app._new_analytics_stat(),
            "window_models": {},
            "all_models": {},
            "realms": {},
            "last_at": 0,
        }

    for entry in app.configured_keys():
        k_id = entry.get("id") or ""
        if not k_id:
            continue
        declared = entry.get("realm") or ""
        # A key bound to the other exit can never have rows in this view.
        if realm and declared and declared != realm:
            continue
        rows[k_id] = empty_row(k_id, entry.get("name") or k_id, declared,
                               entry.get("enabled", True) is not False, "panel")
    # The launcher key (--api-key / API_KEY) lives in no settings file, so it
    # is only ever visible as an id in the log. It is not an attribution
    # dimension: once the panel holds any key of its own the launcher key is
    # no longer accepted at all (see identify_key), so an unused one is a
    # permanent zero that says nothing about who spent what. Give it a row
    # only when the log shows it was actually used - the only state in which
    # it carries history worth reconciling.
    if "launcher" not in rows and "launcher" in key_map:
        rows["launcher"] = empty_row("launcher", "启动参数", "", True, "launcher")

    def adopt(row, km):
        row["window"] = km["window"]
        row["all_time"] = km["all_time"]
        row["window_models"] = km["window_models"]
        row["all_models"] = km["all_models"]
        row["realms"] = km["realms"]
        row["last_at"] = km["last_at"]

    unknown = None
    for k_id, km in key_map.items():
        if k_id == app.KEY_BUCKET_BEFORE:
            rows[k_id] = empty_row(k_id, "(切换前)", "", False, "bucket")
            adopt(rows[k_id], km)
        elif k_id == app.KEY_BUCKET_ANON:
            rows[k_id] = empty_row(k_id, "(无 key)", "", False, "bucket")
            adopt(rows[k_id], km)
        elif k_id in rows:
            adopt(rows[k_id], km)
        else:
            if unknown is None:
                unknown = rows[app.KEY_BUCKET_UNKNOWN] = empty_row(
                    app.KEY_BUCKET_UNKNOWN, "(未知 key)", "", False, "bucket")
            app._add_analytics_stat(unknown["window"], km["window"])
            app._add_analytics_stat(unknown["all_time"], km["all_time"])
            for tgt, src in ((unknown["window_models"], km["window_models"]),
                             (unknown["all_models"], km["all_models"])):
                for mid, s in src.items():
                    dst = tgt.setdefault(mid, {"requests": 0, "tokens": 0, "reasoning": 0})
                    dst["requests"] += s["requests"]
                    dst["tokens"] += s["tokens"]
                    dst["reasoning"] += s["reasoning"]
            for k_realm, count in km["realms"].items():
                unknown["realms"][k_realm] = unknown["realms"].get(k_realm, 0) + count
            unknown["last_at"] = max(unknown["last_at"], km["last_at"])

    out = []
    for row in rows.values():
        if (row["source"] == "panel" and not row["enabled"]
                and not row["window"]["requests"] and not row["window"]["errors"]):
            continue
        app._finalize_analytics_stat(row["window"])
        app._finalize_analytics_stat(row["all_time"])
        row["models"], row["models_other"] = app._top_models(row["window_models"])
        # A key with no realm binding follows the model it is asked for, so it
        # can serve both exits - and then its credit column adds up two
        # different products' prices. The page has to be able to say so.
        row["cross_realm"] = len([x for x in row["realms"] if x]) > 1
        out.append(row)
    out.sort(key=lambda r: (-r["window"]["total_tokens"], -r["all_time"]["total_tokens"], r["name"]))
    return out


def _enrich_accounts_from_pool(acct_map, realm=None):
    """Attach nickname/realm/credits for accounts that saw no traffic."""
    if app.POOL:
        for a in app.POOL.accounts:
            if realm and a.realm != realm:
                continue
            if a.uid in acct_map:
                acct_map[a.uid]["nickname"] = a.nickname
                acct_map[a.uid]["realm"] = a.realm
                acct_map[a.uid]["domain"] = a.domain
                acct_map[a.uid]["credits"] = getattr(a, "credits", None) or {}
            else:
                    acct_map[a.uid] = {
                        "uid": a.uid,
                        "nickname": a.nickname,
                        "realm": a.realm,
                        "domain": a.domain,
                        "credits": getattr(a, "credits", None) or {},
                        "window": app._new_analytics_stat(),
                        "all_time": app._new_analytics_stat(),
                        "window_models": {},
                        "all_models": {},
                    }


def _finalize_analytics_stat(stat_obj):
        p = stat_obj["prompt_tokens"]
        c = stat_obj["cached_tokens"]
        out = stat_obj["completion_tokens"]
        reas = stat_obj["reasoning_tokens"]
        stat_obj["cache_hit_pct"] = round((c / p * 100), 1) if p > 0 else 0.0
        stat_obj["reasoning_ratio"] = round((reas / out * 100), 1) if out > 0 else 0.0
        stat_obj["ttft_ms_avg"] = round(stat_obj["ttft_sum"] / stat_obj["ttft_n"]) if stat_obj["ttft_n"] > 0 else 0
        stat_obj["speed_avg"] = round(stat_obj["speed_sum"] / stat_obj["speed_n"], 1) if stat_obj["speed_n"] > 0 else 0.0
        stat_obj["elapsed_ms_avg"] = round(stat_obj["elapsed_sum"] / stat_obj["elapsed_n"]) if stat_obj["elapsed_n"] > 0 else 0
        return stat_obj


def _compute_usage_analytics_uncached(realm=None, since=None, until=None, stats=None):
    stats, stats_owned = app._stats_scan(stats)
    try:
        """Detailed analytics for Token, Cache, and Reasoning metrics page."""
        # 与 /usage 快照同一条规矩：一次扫描里总开关只问一次，值传进折叠与指纹。
        pricing_on = stats["pricing_on"]
        all_maps, offset = app._analytics_all_time(realm, pricing_on)
        if since is None and until is None:
            # An open window covers every row, so the windowed half is the
            # all-time fold over again; the merge copies the two apart.
            win_maps = all_maps
        else:
            # The all-time half is not re-folded: the windowed half comes from
            # the day buckets that fold advanced (or, failing that, from a pass
            # that stops where that fold stopped), so one page never mixes two
            # reads.
            win_maps = app._analytics_window(realm, since, until, offset, pricing_on)
        return app._finish_analytics(all_maps, win_maps, realm, since, until)
    finally:
        if stats_owned:
            del app._usage_scan_local.stats


def _finish_analytics(all_maps, win_maps, realm, since, until):
    parts = app._merge_analytics_halves(all_maps, win_maps)
    acct_map = parts["accts"]
    model_map = parts["models"]
    key_map = parts["keys"]
    app._enrich_accounts_from_pool(acct_map, realm=realm)
    all_summary = parts["summary"]
    window_summary = parts["window_summary"]
    app._finalize_analytics_stat(all_summary)
    app._finalize_analytics_stat(window_summary)
    for a in acct_map.values():
        app._finalize_analytics_stat(a["window"])
        app._finalize_analytics_stat(a["all_time"])
    for m in model_map.values():
        app._finalize_analytics_stat(m["window"])
        app._finalize_analytics_stat(m["all_time"])
    accts_list = sorted(acct_map.values(), key=lambda a: (-a["window"]["total_tokens"], -a["all_time"]["total_tokens"]))
    models_list = sorted(model_map.values(), key=lambda m: (-m["window"]["total_tokens"], -m["all_time"]["total_tokens"]))
    keys_list = app._build_key_rows(key_map, realm=realm)
    return {
        # The resolved window travels with the payload so the page can label
        # its first column from what the server actually applied, not from
        # what the panel hoped it sent.
        "window": {"since": since, "until": until},
        "realm": realm or "all",
        # Cost figures are CNY; the panel divides by this rate to show USD.
        "usd_cny": wb_pricing.usd_cny(),
        "summary": {"window": window_summary, "all_time": all_summary},
        "accounts": accts_list,
        "models": models_list,
        # Same rows, folded by the API key that called the gateway instead of
        # by the upstream account that served the call. One key can be served
        # by several accounts and one account can serve several keys, so this
        # is a second view of the same spend, not a breakdown of it.
        "keys": keys_list,
    }


def _archive_rollup_context(plain):
    archive = [list(stamp) if stamp else None for stamp in wb_usage_io.archive_stamp(plain)]
    realm = app._realm_inputs()
    if not any(archive) or realm is None or not app._realm_fold_reproducible(realm[1]):
        return None
    return [app._ARCHIVE_ROLLUP_VERSION, archive, app._realm_inputs_key(realm),
            [os.environ.get("TZ"), list(time.tzname), time.timezone, time.altzone],
            [app._usage_day_buckets_enabled(), app._usage_day_keep_days(),
             app._usage_hour_keep_days(), app._usage_hour_keep_hours()],
            app._pricing_stats_key(app._pricing_inputs())]


def _archive_rollup_states(pricing):
    snap, analytics, series = [
        {"days": {}, "days_floor": None, "hits": [], "hits_overflow": False}
        for _ in range(3)]
    snap.update(snap=app._empty_stats(), hours_floor_at=None)
    analytics.update(maps=app._new_analytics_maps(), max_at=0, hours_keep=True)
    series.update(max_at=0, credits=[], minutes={}, history_days=374)
    for state in (snap, analytics):
        state["pricing"] = app._pricing_record_new() if pricing[0] else None
    return snap, analytics, series


def _archive_rollup_valid(value, context, pricing):
    if not isinstance(value, dict) or value.get("context") != context:
        return False
    states = value.get("states")
    if not isinstance(states, list) or len(states) != 3:
        return False
    if not all(isinstance(state, dict) and "days_floor" in state and app._usage_cache_hits_ok(
            state.get("hits"), state.get("hits_overflow")) for state in states):
        return False
    snap, analytics, series = states
    return (
        app._usage_cache_snapshot_ok(snap.get("snap"))
        and app._usage_cache_analytics_ok(analytics.get("maps"))
        and app._usage_cache_days_ok(snap.get("days"), snap.get("days_floor"),
                                 app._usage_cache_snapshot_ok)
        and app._usage_cache_days_ok(analytics.get("days"), analytics.get("days_floor"),
                                 app._usage_cache_analytics_day_ok)
        and app._usage_cache_days_ok(series.get("days"), series.get("days_floor"),
                                 app._usage_cache_series_bucket_ok)
        and "hours_floor_at" in snap
        and (snap["hours_floor_at"] is None or app._usage_cache_number(snap["hours_floor_at"]))
        and app._usage_cache_number(analytics.get("max_at"))
        and app._usage_cache_number(series.get("max_at"))
        and isinstance(series.get("minutes"), list)
        and app._usage_cache_series_minutes_ok(series["minutes"])
        and app._usage_cache_credits_ok(series.get("credits"))
        and all("pricing" in state and app._pricing_used_unchanged(state["pricing"], pricing)
                for state in (snap, analytics)))


def _get_archive_rollup(segment, stop, progress=None):
    start, size, _, _, plain = segment
    with app._archive_rollup_lock:
        if stop.is_set():
            return None
        context = app._archive_rollup_context(plain)
        pricing = app._pricing_inputs()
        if context is None or pricing is None:
            return None
        cached = wb_usage_io.read_rollup(plain)
        if app._archive_rollup_valid(cached, context, pricing):
            return cached["states"]
        snap, analytics, series = app._archive_rollup_states(pricing)
        started = time.monotonic()
        chunks = 0

        def fold(row):
            app._fold_snapshot_state(row, snap, None, pricing[0], pricing)
            app._fold_analytics_state(row, analytics, None, pricing[0], pricing)
            app._fold_usage_series(row, None, series)

        end, offset = start + size, start
        while offset < end and not stop.is_set():
            chunk_t0 = time.monotonic()
            cap = wb_usage_io.scan_boundary(app.USAGE_LOG, offset, end, app._BOARD_SCAN_BYTES)
            advanced, error = app._read_usage_rows(offset, fold, cap)
            if error is not None or advanced <= offset:
                return None
            offset = advanced
            chunks += 1
            if progress is not None:
                progress(offset)
            chunk_dt = time.monotonic() - chunk_t0
            stop.wait(min(0.05, max(0.005, chunk_dt * 0.5)))
        if offset != end or context != app._archive_rollup_context(plain):
            return None
        for state in (snap, analytics):
            app._pricing_record_close(state["pricing"], pricing)
        if not app._pricing_unchanged(pricing, app._pricing_inputs()):
            return None
        app._prune_series_minutes(series)
        series["minutes"] = app._usage_cache_minutes_copy(series["minutes"])
        value = {"context": context, "states": [snap, analytics, series]}
        try:
            wb_usage_io.write_rollup(plain, value)
        except (OSError, ValueError) as exc:
            app.log("usage archive rollup write failed: %s" % exc, level="WARN", tag="usage")
        elapsed = time.monotonic() - started
        if elapsed >= 0.5:
            app.log("usage archive rollup rebuilt %s (%d KB, %d chunks, %.2fs)" % (
                os.path.basename(plain), max(1, size // 1024), chunks, elapsed),
                level="INFO", tag="usage")
        return value["states"]


def _merge_rollup_price(dst, src):
    if src is None or dst is None:
        return
    dst["refs"].update(src["refs"])
    stamps = [at for at in (dst["timeline_at"], src["timeline_at"]) if at is not None]
    dst["timeline_at"] = max(stamps) if stamps else None
    for key in ("timeline_models", "unresolved"):
        dst[key] = sorted(set(dst[key]) | set(src[key]))
    dst["backfilled"] |= src["backfilled"]
    dst["builtin"] = src["builtin"] or dst["builtin"]


def _add_series_totals(dst, src):
    for field in app._USAGE_CACHE_SERIES_NUMBERS:
        if field != "at":
            dst[field] += src[field]


def _merge_rollup_days(dst, src, add):
    floors = [v for v in (dst["days_floor"], src["days_floor"]) if v is not None]
    floor = max(floors) if floors else None
    dst["days_floor"] = floor
    days = dst["days"]
    for key, bucket in src["days"].items():
        if floor is not None and key < floor:
            continue
        if key not in days:
            days[key] = bucket
            continue
        current = days[key]
        add(current, bucket)
        left, right = current.get("hours"), bucket.get("hours")
        if left is not None and right is not None:
            for hour, sub in right.items():
                if hour in left:
                    add(left[hour], sub)
                else:
                    left[hour] = sub
        elif "hours_floor_at" in dst:
            current["hours"] = None
        else:
            current.pop("hours", None)
    for key in list(days):
        if floor is not None and key < floor:
            del days[key]
    if days:
        app._prune_day_buckets(dst, days, max(days))
    hits = dst["hits"] + src["hits"]
    dst["hits_overflow"] |= src["hits_overflow"] or len(hits) > app._CLOSED_WINDOW_HITS_MAX
    dst["hits"] = hits[:app._CLOSED_WINDOW_HITS_MAX]


def _merge_archive_rollup(name, dst, src, pricing):
    if name == "snapshot":
        app._add_usage_snapshot(dst["snap"], src["snap"])
        floors = [v for v in (dst["hours_floor_at"], src["hours_floor_at"]) if v is not None]
        dst["hours_floor_at"] = max(floors) if floors else None
        app._merge_rollup_days(dst, src, app._add_usage_snapshot)
    elif name == "analytics":
        app._add_analytics_window_maps(dst["maps"], src["maps"], app._ANALYTICS_ALL)
        dst["max_at"] = max(dst["max_at"], src["max_at"])
        app._merge_rollup_days(dst, src, app._add_analytics_window_maps)
    else:
        dst["max_at"] = max(dst["max_at"], src["max_at"])
        app._merge_rollup_days(dst, src, app._add_series_totals)
        dst["credits"] = sorted(
            dst["credits"] + src["credits"], key=lambda row: -row["at"])[:app._SERIES_CREDITS_KEEP]
        for key, bucket in app._usage_cache_minutes_state(src["minutes"]).items():
            if key in dst["minutes"]:
                app._add_series_totals(dst["minutes"][key], bucket)
            else:
                dst["minutes"][key] = bucket
        app._prune_series_minutes(dst)
        return
    app._merge_rollup_price(dst["pricing"], src["pricing"])
    app._pricing_record_close(dst["pricing"], pricing)


def _apply_archive_rollup(readers, segment, chunks):
    start, size = segment[:2]
    end = start + size
    pricing = app._pricing_inputs()
    realm = app._realm_inputs()
    if pricing is None or not all(
            app._pricing_used_unchanged(state["pricing"], pricing) for state in chunks[:2]):
        return False
    tail = app._log_tail_signature(end)
    if tail is None:
        return False
    pruned_exists = wb_usage_io.pruned_stamp(app.USAGE_LOG) is not None
    advanced = False
    for (name, lock, states, _), chunk in zip(readers, chunks):
        with lock:
            state = states.get(None)
            if state is None or state["offset"] != start or state["realm"] != realm:
                continue
            if start == 0 and pruned_exists and not state.get("pruned_loaded"):
                continue
            if name != "series" and (
                    state.get("stats_key") != app._pricing_stats_key(pricing)
                    or not app._pricing_used_unchanged(state["pricing"], pricing)):
                continue
            app._merge_archive_rollup(name, state, chunk, pricing)
            state.update(offset=end, tail=tail)
            advanced = True
    return advanced


def _warm_usage_board(stop, progress):
    """Advance the three dashboard folds together, sharing each parsed batch."""
    target = wb_usage_io.log_key(app.USAGE_LOG)[0]
    readers = (
        ("snapshot", app._usage_snap_state_lock, app._usage_snap_state, app._usage_snap_state_ready),
        ("analytics", app._analytics_state_lock, app._analytics_state, app._analytics_state_ready),
        ("series", app._series_state_lock, app._series_state, app._usage_series_state_ready),
    )
    pricing = wb_pricing.pricing_enabled()
    segments = (wb_usage_io.sealed_segments(app.USAGE_LOG)
                if app.USAGE_BOARD is not None and app._usage_cache_enabled() else ())
    starts = [segment[0] for segment in segments]
    if segments:
        # Adopt existing checkpoints before deciding which sealed segment is
        # next. A zero ceiling lets all three readers validate without I/O
        # past their current offsets.
        app._usage_scan_local.batch = 0, {}, {}
        try:
            for name, lock, _, advance in readers:
                with lock:
                    advance(None) if name == "series" else advance(None, pricing)
        finally:
            del app._usage_scan_local.batch
    previous = None
    next_checkpoint = time.monotonic() + 30
    while not stop.is_set():
        offsets = []
        for _, lock, states, _ in readers:
            with lock:
                offsets.append(states.get(None, {}).get("offset", 0))
        start = min(offsets)
        progress(min(start, target), target)
        if offsets == previous:
            # An unfinished line is left for the next append.
            return
        previous = offsets
        index = bisect.bisect_left(starts, start)
        if index < len(starts):
            if starts[index] == start and start + segments[index][1] <= target:
                rollup = app._get_archive_rollup(
                    segments[index], stop, lambda current: progress(current, target))
                if rollup is not None and app._apply_archive_rollup(readers, segments[index], rollup):
                    continue
        cap = wb_usage_io.scan_boundary(app.USAGE_LOG, min(start, target), target,
                                        app._BOARD_SCAN_BYTES)
        if index < len(starts) and starts[index] > start:
            cap = min(cap, starts[index])
        completed = []
        app._usage_scan_local.batch = cap, {}, {}
        try:
            for name, lock, states, advance in readers:
                with lock:
                    if name == "series":
                        _, offset, error = advance(None)
                    else:
                        _, offset, error = advance(None, pricing)
                    if error is not None:
                        states.pop(None, None)
                        raise error
                completed.append(offset)
        finally:
            del app._usage_scan_local.batch
        done = min(completed) >= target
        if done or time.monotonic() >= next_checkpoint or previous == completed:
            for reader, offset in zip(readers, completed):
                app._usage_cache_maybe_save(reader[0], offset)
            next_checkpoint = time.monotonic() + 30
        if done:
            progress(target, target)
            return
        stop.wait(0.01)


class _PrunedUsageAggregator:
    """Compact hourly summary accumulator for dropped usage.jsonl rows."""

    def __init__(self, pricing=None, existing_rows=()):
        self.pricing = pricing
        self.buckets = {}
        for row in existing_rows:
            self.add(row)

    def add(self, row):
        if not isinstance(row, dict):
            return
        outcome = app.row_outcome(row)
        at = row.get("at")
        has_at = isinstance(at, (int, float)) and math.isfinite(at)
        hour_epoch = int(at // 3600) * 3600 if has_at else 0
        at_val = float(at) if has_at else 0.0
        at_min = row.get("_agg_at_min") if row.get("_agg") else at_val
        if not isinstance(at_min, (int, float)) or not math.isfinite(at_min):
            at_min = at_val

        realm = app.row_realm(row) or ""
        model = row.get("model") or ""
        account = row.get("account") or ""
        key_sentinel = None if "key" not in row else (row.get("key") or "")

        if row.get("_agg"):
            count = int(row.get("_agg_count") or 1)
            cost_cny = float(row.get("_agg_cost_cny") or 0.0)
            cost_known = bool(row.get("_agg_cost_known"))
            missing_n = int(row.get("_agg_cost_missing_n") or 0)
            ttft_sum = float(row.get("ttft_ms") or 0.0)
            ttft_n = int(row.get("_ttft_n") or 0)
            speed_sum = float(row.get("tokens_per_sec") or 0.0)
            speed_n = int(row.get("_speed_n") or 0)
            elapsed_sum = float(row.get("elapsed_ms") or 0.0)
            elapsed_n = int(row.get("_elapsed_n") or 0)
            sample_tokens = int(row.get("_credit_sample_tokens") or 0)
            sample_credits = float(row.get("_credit_sample_credits") or 0.0)
            sample_n = int(row.get("_credit_sample_n") or 0)
        else:
            count = 1
            if outcome == "client_aborted":
                cost_known = False
                cost_cny = 0.0
                missing_n = 0
            else:
                cost = app._row_cost(row, self.pricing, True)
                cost_known = bool(cost.get("known"))
                cost_cny = float(cost.get("cny") or 0.0) if cost_known else 0.0
                missing_n = 0 if cost_known else 1
            ttft_v = row.get("ttft_ms") or 0
            ttft_sum = float(ttft_v) if ttft_v else 0.0
            ttft_n = 1 if ttft_v else 0
            speed_v = row.get("tokens_per_sec") or 0
            speed_sum = float(speed_v) if speed_v else 0.0
            speed_n = 1 if speed_v else 0
            elapsed_v = row.get("elapsed_ms") or 0
            elapsed_sum = float(elapsed_v) if elapsed_v else 0.0
            elapsed_n = 1 if elapsed_v else 0
            vals = app._analytics_row_values(row)
            sample_tokens = int(app._model_credit_sample_tokens(row, outcome, vals) or 0)
            sample_credits = float(vals[5] or 0.0) if sample_tokens else 0.0
            sample_n = 1 if sample_tokens else 0

        bkey = (hour_epoch, realm, model, account, key_sentinel, outcome, cost_known)
        bucket = self.buckets.get(bkey)
        if bucket is None:
            bucket = self.buckets[bkey] = {
                "_agg": True,
                "_agg_count": 0,
                "_agg_at_min": at_min,
                "at": at_val,
                "iso": row.get("iso") or "",
                "realm": realm,
                "model": model,
                "account": account,
                "outcome": outcome,
                "error": outcome != "completed",
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "reasoning_tokens": 0,
                "cached_tokens": 0,
                "total_tokens": 0,
                "credit": 0.0,
                "ttft_ms": 0.0,
                "_ttft_n": 0,
                "tokens_per_sec": 0.0,
                "_speed_n": 0,
                "elapsed_ms": 0.0,
                "_elapsed_n": 0,
                "_credit_sample_tokens": 0,
                "_credit_sample_credits": 0.0,
                "_credit_sample_n": 0,
                "_agg_cost_cny": 0.0,
                "_agg_cost_known": cost_known,
                "_agg_cost_missing_n": 0,
                "_has_key": key_sentinel is not None,
                "_key_val": key_sentinel or "",
            }
        bucket["_agg_count"] += count
        if has_at and (bucket["at"] == 0.0 or at_val >= bucket["at"]):
            bucket["at"] = at_val
            if row.get("iso"):
                bucket["iso"] = row["iso"]
        if has_at and (bucket["_agg_at_min"] == 0.0 or at_min < bucket["_agg_at_min"]):
            bucket["_agg_at_min"] = at_min
        for field in ("prompt_tokens", "completion_tokens", "reasoning_tokens",
                      "cached_tokens", "total_tokens"):
            bucket[field] += int(row.get(field) or 0)
        bucket["credit"] += float(row.get("credit") or 0.0)
        bucket["ttft_ms"] += ttft_sum
        bucket["_ttft_n"] += ttft_n
        bucket["tokens_per_sec"] += speed_sum
        bucket["_speed_n"] += speed_n
        bucket["elapsed_ms"] += elapsed_sum
        bucket["_elapsed_n"] += elapsed_n
        bucket["_credit_sample_tokens"] += sample_tokens
        bucket["_credit_sample_credits"] += sample_credits
        bucket["_credit_sample_n"] += sample_n
        bucket["_agg_cost_cny"] += cost_cny
        bucket["_agg_cost_missing_n"] += missing_n

    def rows(self):
        out = []
        for bucket in self.buckets.values():
            item = dict(bucket)
            has_key = item.pop("_has_key", False)
            key_val = item.pop("_key_val", "")
            if has_key:
                item["key"] = key_val
            if not item.get("realm"):
                item.pop("realm", None)
            out.append(item)
        out.sort(key=lambda r: r.get("at") or 0)
        return out


def _invalidate_usage_after_prune():
    """Drop disk checkpoints and in-memory usage folds after log compaction."""
    for path in [app._usage_cache_path(), app.RECENT_INDEX_FILE] + [
        app._usage_cache_kind_path(kind) for kind in app._USAGE_CACHE_KINDS
    ]:
        try:
            os.unlink(path)
        except OSError:
            pass
    with app._usage_snap_state_lock:
        app._usage_snap_state.clear()
    with app._analytics_state_lock:
        app._analytics_state.clear()
    with app._series_state_lock:
        app._series_state.clear()
    with app._byacct_state_lock:
        app._byacct_state.update({"buckets": None, "offset": 0, "key": None, "tail": b"",
                              "pruned_stamp": None, "pruned_loaded": False})
    with app._daily_usage_lock:
        app._daily_usage.update({"day": None, "totals": None, "credits": None,
                             "models": None, "keytokens": None,
                             "requests": None, "ok_tokens": None, "cached": None,
                             "offset": 0,
                             "key": None, "tail": None, "pruned_stamp": None,
                             "pruned_loaded": False, "at": 0.0})
    with app._model_credit_trend_lock:
        app._model_credit_trend_state.clear()
        app._model_credit_window_state.clear()
    with app._snap_lock:
        app._snap_cache.clear()
    with app._analytics_lock:
        app._analytics_cache.clear()
    with app._byacct_lock:
        app._byacct_cache.update({"at": 0.0, "data": None})
    with app._series_lock:
        app._series_cache.clear()
    with app._perf_lock:
        app._perf_cache.clear()
        app._perf_state.clear()
    with app._recent_reply_lock:
        app._recent_replies.clear()
    with app._recent_index_lock:
        app._recent_index_restart(
            app._recent_index_state,
            app._recent_index_realm_map_json(app._account_realm_map()),
        )
    with app._count_lock:
        app._count_cache.clear()
    with app._count_state_lock:
        app._count_state.update({"offset": 0, "key": None, "tail": b"", "n": 0, "n_realm": {}})
    if app.USAGE_BOARD is not None and hasattr(app.USAGE_BOARD, "reset"):
        app.USAGE_BOARD.reset()


def prune_usage_history(keep_days=None, keep_rows=None, now=None):
    """Prune old rows from usage.jsonl/.segments while folding them into pruned rollup."""
    cfg = wb_settings.usage_config(app.ACCOUNTS_DIR)
    days = cfg["retention_days"] if keep_days is None else max(0, int(keep_days))
    rows = cfg["retention_max_rows"] if keep_rows is None else max(0, int(keep_rows))
    pricing = app._pricing_inputs(True)
    ledger = wb_ledger.store(app.USAGE_LOG)
    agg = app._PrunedUsageAggregator(
        pricing=pricing,
        existing_rows=() if ledger else wb_usage_io.iter_pruned_rows(app.USAGE_LOG),
    )
    if ledger:
        res = ledger.prune(max(0, days), max(0, rows), now, agg)
    else:
        res = wb_usage_io.prune_usage_log(
            app.USAGE_LOG,
            keep_days=days,
            keep_rows=rows,
            now=now,
            fold_dropped=agg.add,
            commit_dropped=lambda: wb_usage_io.write_pruned_rows(app.USAGE_LOG, agg.rows()),
        )
    pruned_rows = int(res.get("pruned_rows") or 0)
    kept_rows = int(res.get("kept_rows") or 0)
    freed_bytes = int(res.get("freed_bytes") or 0)
    if pruned_rows > 0:
        app._invalidate_usage_after_prune()
        if app.USAGE_DB is not None and not getattr(app.USAGE_DB, "primary", False):
            app.USAGE_DB.wake.set()
        app.log("usage pruned: pruned=%d kept=%d freed=%dB"
            % (pruned_rows, kept_rows, freed_bytes), tag="usage")
    disk = wb_usage_io.usage_disk_bytes(app.USAGE_LOG)
    if res.get("skipped"):
        msg = "未启用保留上限，跳过清理"
    elif pruned_rows > 0:
        msg = "已归档清理 %d 条旧明细，保留 %d 条（释放 %.2f MB）" % (
            pruned_rows, kept_rows, freed_bytes / (1024 * 1024))
    else:
        msg = "当前没有超出保留策略的旧明细（共 %d 条）" % kept_rows
    return {
        **res,
        "retention_days": days,
        "retention_max_rows": rows,
        "disk": disk,
        "message": msg,
    }


def _maintain_usage_archive(stop):
    limit = wb_usage_io.rotation_bytes()
    if not wb_ledger.store(app.USAGE_LOG):
        wb_usage_io.rotate(app.USAGE_LOG, limit)
        wb_usage_io.maintain_archive(app.USAGE_LOG, limit, stop)
    if app._usage_cache_enabled() and not stop.is_set():
        for segment in reversed(wb_usage_io.sealed_segments(app.USAGE_LOG)):
            plain = segment[4]
            if not os.path.isfile(plain + ".rollup.gz"):
                app._get_archive_rollup(segment, stop)
                break
    if not stop.is_set():
        cfg = wb_settings.usage_config(app.ACCOUNTS_DIR)
        if cfg["retention_days"] > 0 or cfg["retention_max_rows"] > 0:
            now_mono = time.monotonic()
            if app._last_auto_prune_at <= 0.0 or (now_mono - app._last_auto_prune_at) >= app._AUTO_PRUNE_INTERVAL_SECONDS:
                app._last_auto_prune_at = now_mono
                try:
                    app.prune_usage_history(
                        keep_days=cfg["retention_days"],
                        keep_rows=cfg["retention_max_rows"],
                    )
                except Exception as exc:
                    app.log("usage auto prune failed: %s" % exc, level="WARN", tag="usage")


def _board_series(lo, hi, step, realm=None):
    """Reuse full days, with exact row scans for the two edges."""
    state_realm = None if not realm or realm == "all" else realm
    parts = None
    if step in (3600, 86400):
        with app._series_state_lock:
            state = app._series_state.get(state_realm)
            if state:
                parts = app._usage_day_window_parts(state, lo, hi)
            if parts:
                days, edges = parts
                origin = app._local_midnight(lo) if step == 86400 else app._local_hour_start(lo)
                if any((day["at"] - origin) % step for day in days):
                    parts = None
                elif step == 86400:
                    entries = [app._series_output_bucket(day) for day in days]
                elif all("hours" in day for day in days):
                    entries = [app._series_output_bucket(hour) for day in days
                               for hour in day["hours"].values()]
                else:
                    parts = None
    if parts is None:
        out = app._usage_timeseries_uncached(state_realm, lo, hi, step)
        out.pop("credits", None)
        return out
    for start, end in edges:
        edge = app._usage_timeseries_scan(state_realm, start, end, step)
        entries.extend(edge["series"])
    if (len({item["at"] for item in entries}) != len(entries)
            or any((item["at"] - origin) % step for item in entries)):
        out = app._usage_timeseries_scan(state_realm, lo, hi, step)
        out.pop("credits", None)
        return out
    return {"series": sorted(entries, key=lambda item: item["at"]),
            "since": lo, "until": hi, "bucket_seconds": step}


def _board_heat(now, realm=None):
    state_realm = None if not realm or realm == "all" else realm
    lo, hi = app._local_midnight(now, 372), app._local_midnight(now, -1)
    with app._series_state_lock:
        state = app._series_state.get(state_realm)
        if state and app._days_cover(state, app._local_day_key(lo)):
            return {"series": [{"at": day["at"], "requests": day["requests"],
                                "total_tokens": day["total_tokens"]}
                               for day in state["days"].values() if lo <= day["at"] < hi]}
    return app._board_series(lo, math.nextafter(hi, -math.inf), 86400, realm)


def _board_previous(period, start, now, step, realm=None, series=None):
    if period in ("today", "week", "month", "d3", "d30"):
        if period == "month":
            prev_start = app._local_midnight(start - 1)
            prev_start = app._local_midnight(prev_start, time.localtime(prev_start).tm_mday - 1)
        elif period in ("today", "week"):
            prev_start = app._local_midnight(start, 7 if period == "week" else 1)
        else:
            prev_start = start - (now - start)
        prev_end = min(start, prev_start + (now - start))
        rows = (series or app._board_series)(prev_start, prev_end, step, realm)["series"]
        fields = {"tok": "total_tokens", "req": "requests", "cred": "credit",
                  "prompt": "prompt_tokens", "cached": "cached_tokens"}
        result = {name: sum(row.get(field, 0) for row in rows)
                  for name, field in fields.items()}
        if result["tok"] or result["req"]:
            return result
    return None


def _native_board(ledger, key, matrix, stop, progress):
    period, since, until, realm = key[:4]
    now = time.time()
    lo, hi = app._usage_board_window(period, since, until, now)
    end = now if hi is None else hi
    start = lo if lo is not None else app._local_midnight(now, 365) if period == "all" else end - 86400
    span = end - start
    step = 60 if span <= 21600 else 3600 if span <= 14 * 86400 else 86400
    with wb_board_rollups.snapshot(app, ledger, stop, progress) as view:
        if len(key) > 4 and key[4] and app._pricing_stats_key(view.pricing) != key[4]:
            raise RuntimeError("usage statistics settings changed")
        total, window = view.analytics(realm, lo, hi)
        analytics = app._finish_analytics(total, window, None if realm == "all" else realm, lo, hi)
        series = view.series(start, end, step, realm)
        series.update(since=start, until=end, bucket_seconds=step)
        core = dict(analytics=analytics, series=series)
        if not matrix:
            return core, None
        if hasattr(progress, "publish"):
            progress.publish(core)
        heat = view.heat(now, realm)
        previous = app._board_previous(period, start, now, step, realm, view.series)
    return core, dict(perf=app.perf_stats(realm=realm), heat=heat, previous=previous)


def _build_usage_board(key, matrix, stop, progress):
    ledger = wb_ledger.store(app.USAGE_LOG)
    if ledger:
        try:
            return app._native_board(ledger, key, matrix, stop, progress)
        except InterruptedError:
            return None, None
        except Exception as exc:
            app.log("board rollup unavailable (%s), using ledger" % type(exc).__name__,
                level="WARN", tag="usage")

    period, since, until, realm = key[:4]
    expected_stats_key = key[4] if len(key) > 4 else None
    # 具体出口的 board 只需要该出口的折叠：先预热全出口会白扫一遍日志。
    if realm == "all":
        app._warm_usage_board(stop, progress)
    if stop.is_set():
        return None, None
    now = time.time()
    lo, hi = app._usage_board_window(period, since, until, now)
    shi = now if hi is None else hi
    slo = lo if lo is not None else app._local_midnight(now, 365) if period == "all" else shi - 86400
    span = shi - slo
    step = 60 if span <= 6 * 3600 else 3600 if span <= 14 * 86400 else 86400
    app._usage_scan_local.board_window = True
    try:
        analytics = app._compute_usage_analytics_uncached(
            realm=None if realm == "all" else realm, since=lo, until=hi)
    finally:
        del app._usage_scan_local.board_window
    if expected_stats_key and app._pricing_stats_key(app._pricing_inputs()) != expected_stats_key:
        raise RuntimeError("usage statistics settings changed; rebuild on the new key")
    core = {
        "analytics": analytics,
        "series": app._board_series(slo, shi, step, realm),
    }
    if not matrix:
        return core, None
    if expected_stats_key and app._pricing_stats_key(app._pricing_inputs()) != expected_stats_key:
        raise RuntimeError("usage statistics settings changed; rebuild on the new key")
    return core, {"perf": app.perf_stats(realm=realm), "heat": app._board_heat(now, realm),
                  "previous": app._board_previous(period, slo, now, step, realm)}


def _preview_usage_today(key, stop):
    if key[0] != "today":
        return None
    preview_realm = None if len(key) <= 3 or not key[3] or key[3] == "all" else key[3]
    now = time.time()
    lo = app._local_midnight(now)
    summary = app._new_analytics_stat()
    pricing_on = wb_pricing.pricing_enabled()
    pricing = app._pricing_inputs(pricing_on)

    def fold(row):
        if stop.is_set():
            raise InterruptedError("usage preview stopped")
        if preview_realm and not app.row_matches_realm(row, preview_realm):
            return
        at = row.get("at") or 0
        outcome = app.row_outcome(row)
        if lo <= at <= now and outcome != "client_aborted":
            cost = app._row_cost(row, pricing, pricing_on)
            app._feed_analytics(summary, app._analytics_row_values(row), outcome != "completed",
                            cost["cny"] if cost["known"] else 0)

    _, error = app._scan_usage_from(
        0, fold, bounds=(lo, now),
        skip_raw=lambda raw: app._line_outside_window_bytes(raw, lo, now))
    if error is not None:
        raise error
    return {"summary": {"window": app._finalize_analytics_stat(summary)},
            "usd_cny": wb_pricing.usd_cny(), "updated_at": now}


def _start_usage_board():
    ledger = wb_ledger.store(app.USAGE_LOG)
    last = None

    def maintain(stop):
        nonlocal last
        app._maintain_usage_archive(stop)
        if not ledger or stop.is_set():
            return
        stamp = ledger.key()
        if stamp != last:
            try:
                with wb_board_rollups.snapshot(app, ledger, stop, board._set_progress):
                    pass
                last = stamp
            except InterruptedError:
                return
            except Exception as exc:
                app.log("board precompute failed (%s)" % type(exc).__name__, level="WARN", tag="usage")

    board = UsageBoard(lambda: wb_usage_io.log_key(app.USAGE_LOG), maintain,
                       app._build_usage_board, lambda exc: app.log(
                           "usage dashboard: %s" % exc, level="WARN", tag="usage"),
                       preview=None if ledger else app._preview_usage_today)
    board.start()
    return board

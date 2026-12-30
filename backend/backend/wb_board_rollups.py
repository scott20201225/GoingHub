"""Disposable SQLite aggregates for the usage dashboard.

A single writer advances an offset in the same transaction as every affected
bucket. The source stays in a WAL read transaction through the edge queries.
No cache content is needed for backup or recovery.
"""
import json
import math
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

import wb_ledger
import wb_time

NAME = "usage-aggregate-cache-board.sqlite3"
AXES = (("models", "usage_model_daily"), ("accts", "usage_account_daily"),
        ("keys", "usage_key_daily"))
SCHEMA = """
CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY, signature TEXT, pos INTEGER);
CREATE TABLE IF NOT EXISTS lifetime(realm TEXT PRIMARY KEY, payload BLOB);
CREATE TABLE IF NOT EXISTS usage_hourly(
 realm TEXT, at INTEGER, series BLOB, payload BLOB, PRIMARY KEY(realm,at));
CREATE TABLE IF NOT EXISTS usage_daily(
 realm TEXT, at INTEGER, series BLOB, summary BLOB, PRIMARY KEY(realm,at));
""" + "".join("CREATE TABLE IF NOT EXISTS " + table +
              "(realm TEXT, at INTEGER, payload BLOB, PRIMARY KEY(realm,at));"
              for _, table in AXES)
LOCK = threading.Lock()


def pack(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


def signature(p, state, pricing):
    if pricing is None:
        raise ValueError("pricing unavailable")
    return json.dumps([1, state["generation"], p._pricing_stats_key(pricing),
                       [p._object_digest(v) for v in pricing[1:4]],
                       p._realm_inputs_key(p._realm_inputs()) if state["legacy"] else None,
                       wb_time.enabled(), time.tzname, time.timezone, time.altzone,
                       os.environ.get("TZ")])


class Snapshot:
    def __init__(self, p, db, source, state, pricing):
        self.p, self.db, self.source = p, db, source
        self.state, self.pricing = state, pricing
        # Fixed-width bins keep repeated DST hours distinct. Local midnight
        # queries use whole hours on either side of any offset change.
        self.origin = p._local_midnight(1700000000) % 86400

    def floor(self, t, width):
        return int((t - self.origin) // width) * width + self.origin

    def lifetime(self, realm):
        row = self.db.execute("SELECT payload FROM lifetime WHERE realm=?", (realm,)).fetchone()
        return json.loads(row[0]) if row else self.p._new_analytics_maps()

    def bucket(self, realm, at, daily):
        db, p = self.db, self.p
        args = realm, at
        if daily:
            columns = ",".join("t%d.payload" % i for i in range(len(AXES)))
            joins = " ".join("JOIN %s t%d USING(realm,at)" % (t, i)
                             for i, (_, t) in enumerate(AXES))
            row = db.execute(
                "SELECT series,summary," + columns + " FROM usage_daily " + joins +
                " WHERE realm=? AND at=?", args).fetchone()
            if row:
                maps = {"summary": json.loads(row[1])}
                for (axis, _), value in zip(AXES, row[2:]):
                    maps[axis] = json.loads(value)
                return json.loads(row[0]), maps
        else:
            row = db.execute("SELECT series,payload FROM usage_hourly WHERE realm=? AND at=?", args).fetchone()
            if row:
                return json.loads(row[0]), json.loads(row[1])
        return p._new_series_bucket(at), p._new_analytics_maps()

    def needs_sync(self):
        sig = signature(self.p, self.state, self.pricing)
        old = self.db.execute("SELECT signature,pos FROM checkpoint WHERE id=1").fetchone()
        return not (old and old == (sig, self.state["offset"]))

    def sync(self, stop, progress):
        p, db = self.p, self.db
        sig = signature(p, self.state, self.pricing)
        old = db.execute("SELECT signature,pos FROM checkpoint WHERE id=1").fetchone()
        target = self.state["offset"]
        if old and old == (sig, target):
            return
        reset = not old or old[0] != sig or old[1] > target
        pos = 0 if reset else old[1]
        if reset:
            for table in ["lifetime", "usage_hourly", "usage_daily"] + [t for _, t in AXES]:
                db.execute("DELETE FROM " + table)
        totals, hours, days = {}, {}, {}

        def flush_days():
            for (realm, at), (series, maps) in days.items():
                db.execute("INSERT OR REPLACE INTO usage_daily VALUES(?,?,?,?)",
                           (realm, at, pack(series), pack(maps["summary"])))
                for axis, table in AXES:
                    db.execute("INSERT OR REPLACE INTO " + table + " VALUES(?,?,?)",
                               (realm, at, pack(maps[axis])))
            days.clear()

        # Accumulate deltas only. Merge each delta into both saved levels
        # exactly once, including late writes into an already sealed hour.
        def commit_deltas(flush_all=False):
            for (realm, at), (series, maps) in hours.items():
                key = realm, self.floor(at, 86400)
                if key not in days:
                    days[key] = self.bucket(*key, True)
                daily, detail = days[key]
                p._add_series_totals(daily, series)
                p._add_analytics_window_maps(detail, maps)
                prev, previous = self.bucket(realm, at, False)
                p._add_series_totals(prev, series)
                p._add_analytics_window_maps(previous, maps)
                db.execute("INSERT OR REPLACE INTO usage_hourly VALUES(?,?,?,?)",
                           (realm, at, pack(prev), pack(previous)))
            hours.clear()
            if flush_all or len(days) >= 32:
                flush_days()

        sql = "SELECT id,raw FROM events" + ("" if reset else " WHERE id>?") + " ORDER BY id"
        for i, (idx, raw) in enumerate(self.source.execute(sql, () if reset else (pos,))):
            if i % 512 == 0:
                if stop.is_set():
                    raise InterruptedError()
                progress(max(0, idx), target)
            row = json.loads(raw)
            hour = self.floor(row.get("at") or 0, 3600)
            targets = []
            for realm in dict.fromkeys(("all", p.row_realm(row))):
                key = realm, hour
                if realm not in totals:
                    totals[realm] = self.lifetime(realm)
                if key not in hours:
                    hours[key] = p._new_series_bucket(hour), p._new_analytics_maps()
                series, maps = hours[key]
                p._feed_series_bucket(series, row)
                targets.extend(((totals[realm], p._ANALYTICS_ALL), (maps, p._ANALYTICS_WINDOW)))
            p._fold_usage_analytics(row, None, *targets[0], self.pricing[0],
                                    also=targets[1:], pricing=self.pricing)
            if len(hours) >= 128 or i % 4096 == 4095:
                commit_deltas(False)
        commit_deltas(True)
        for realm, maps in totals.items():
            db.execute("INSERT OR REPLACE INTO lifetime VALUES(?,?)", (realm, pack(maps)))
        db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?,?)", (sig, target))
        progress(target, target)

    def analytics(self, realm, lo, hi):
        p = self.p
        total = self.lifetime(realm)
        if lo is None and hi is None:
            return total, total
        window = p._new_analytics_maps()
        # Resolve open endpoints using the time index. Align outward so
        # an open side never requires scanning an extra partial hour.
        start, end = lo, hi
        if lo is None:
            earliest = self.source.execute("SELECT min(at) FROM events").fetchone()[0]
            if earliest is None or earliest > hi:
                return total, window
            start = self.floor(earliest, 3600)
        if hi is None:
            latest = self.source.execute("SELECT max(at) FROM events").fetchone()[0]
            if latest is None or latest < lo:
                return total, window
            end = self.floor(latest, 3600) + 3600
        left, right = self.floor(start, 3600), self.floor(end, 3600)
        first = left if left == start else left + 3600
        day = self.floor(first + 86399, 86400)
        last = self.floor(right, 86400)
        if day < last:
            columns = ",".join("t%d.payload" % i for i in range(len(AXES)))
            joins = " ".join("JOIN %s t%d USING(realm,at)" % (t, i)
                             for i, (_, t) in enumerate(AXES))
            sql = ("SELECT summary," + columns + " FROM usage_daily " + joins +
                   " WHERE realm=? AND at>=? AND at<? ORDER BY at")
            for summary, *axes in self.db.execute(sql, (realm, day, last)):
                maps = {axis: json.loads(value) for (axis, _), value in zip(AXES, axes)}
                maps["summary"] = json.loads(summary)
                p._add_analytics_window_maps(window, maps)
            ranges = [(first, day), (last, right)]
        else:
            ranges = [(first, right)]
        for a, b in ranges:
            if a < b:
                for raw, in self.db.execute("SELECT payload FROM usage_hourly WHERE realm=? "
                                            "AND at>=? AND at<? ORDER BY at", (realm, a, b)):
                    p._add_analytics_window_maps(window, json.loads(raw))
        # Upper bounds are inclusive, even exactly on an hour.
        edges = [(start, end)] if first >= right else [(start, math.nextafter(first, -math.inf)), (right, end)]
        for a, b in edges:
            if a > b or (hi is None and a == end):
                continue
            if realm != "all" and not self.state["legacy"]:
                edge_rows = self.source.execute(
                    "SELECT raw FROM events INDEXED BY event_time "
                    "WHERE at BETWEEN ? AND ? AND realm=? ORDER BY at", (a, b, realm))
            else:
                edge_rows = self.source.execute(
                    "SELECT raw FROM events INDEXED BY event_time "
                    "WHERE at BETWEEN ? AND ? ORDER BY at", (a, b))
            for raw, in edge_rows:
                p._fold_usage_analytics(json.loads(raw), realm, window, p._ANALYTICS_WINDOW,
                                        self.pricing[0], pricing=self.pricing)
        return total, window

    def series(self, lo, hi, step, realm):
        p = self.p
        origin = (p._local_midnight(lo) if step == 86400 else
                  p._local_hour_start(lo) if step == 3600 else int(lo) // 60 * 60)
        def scan(a, b):
            return p.wb_usage_sqlite.series(self.source, self.state, None if realm == "all" else realm,
                                            a, b, step, origin, p._series_credit_entry, 0)["series"]
        if step < 3600 or (origin - self.origin) % 3600:
            return {"series": scan(lo, hi)}
        width = 3600
        left = self.floor(lo, width)
        first = left if left == lo else left + width
        last = self.floor(hi, width)
        if first >= last:
            return {"series": scan(lo, hi)}
        out = {}
        def add(entry):
            at = origin + math.floor((entry["at"]-origin)/step) * step
            if at not in out:
                out[at] = p._new_series_bucket(at)
            p._add_series_totals(out[at], entry)
        for raw, in self.db.execute("SELECT series FROM usage_hourly WHERE realm=? "
                                    "AND at>=? AND at<? ORDER BY at", (realm, first, last)):
            add(json.loads(raw))
        for a, b in ((lo, math.nextafter(first, -math.inf)), (last, hi)):
            if a <= b:
                for entry in scan(a, b):
                    add(entry)
        return {"series": [out[k] for k in sorted(out)]}

    def heat(self, now, realm):
        p = self.p
        lo, hi = p._local_midnight(now, 372), p._local_midnight(now, -1)
        cache_key = (realm, lo, hi, self.state["generation"], self.state["offset"],
                     self.db.execute("SELECT signature FROM checkpoint").fetchone()[0])
        cache = getattr(p.USAGE_DB, "_board_heat_cache", {})
        if cache_key not in cache:
            # Fixed UTC offset (wb_time or no DST): daily rollup buckets align
            # 1:1 with local midnight, scanning ~373 rows instead of ~8,952.
            aligned_daily = (
                (wb_time.enabled() or not time.daylight)
                and (lo - self.origin) % 86400 == 0
                and (hi - lo) % 86400 == 0
            )
            if aligned_daily:
                series = []
                for raw, in self.db.execute("SELECT series FROM usage_daily WHERE realm=? "
                                            "AND at>=? AND at<? ORDER BY at", (realm, lo, hi)):
                    bucket = json.loads(raw)
                    series.append(dict(at=bucket["at"], requests=bucket["requests"],
                                       total_tokens=bucket["total_tokens"]))
                result = {"series": series}
            else:
                days = {}
                for raw, in self.db.execute("SELECT series FROM usage_hourly WHERE realm=? "
                                            "AND at>=? AND at<? ORDER BY at", (realm, lo, hi)):
                    bucket = json.loads(raw)
                    day = p._local_midnight(bucket["at"])
                    entry = days.setdefault(day, dict(at=day, requests=0, total_tokens=0))
                    for field in ("requests", "total_tokens"):
                        entry[field] += bucket[field]
                result = {"series": list(days.values())}
            if len(cache) >= 8:
                cache.clear()
            cache[cache_key] = result
            p.USAGE_DB._board_heat_cache = cache
        return cache[cache_key]


@contextmanager
def snapshot(p, ledger, stop, progress):
    path = os.path.join(ledger.directory, NAME)
    if not os.path.exists(path):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    with LOCK, closing(sqlite3.connect(path, timeout=30)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA cache_size=-8000")
        db.executescript(SCHEMA)
        with ledger.connect() as source:
            state = wb_ledger._meta(source)
            if state["legacy"]:
                source.create_function("legacy_realm", 2, lambda a, m: p.row_realm(
                    {"account": a, "model": m}))
            view = Snapshot(p, db, source, state, p._pricing_inputs())
            if view.needs_sync():
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    view.sync(stop, progress)
            yield view

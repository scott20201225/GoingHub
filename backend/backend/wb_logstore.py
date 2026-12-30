"""Optional SQLite persistence for the gateway's runtime log ring.

Off by default. With the switch off the gateway behaves exactly like upstream:
the log lives only in the in-memory ring in wb_proxy, nothing is written to
disk and no database file is created. Switched on, every entry the ring keeps
is also appended to `usage/logs.sqlite3`, so a restart, a crash or a
slow-moving incident can still be read back afterwards.

Three independent retention caps keep the file from growing without bound. Each
one is optional, and "blank" means "no limit on this axis":

  * rows  - keep only the newest N entries
  * days  - drop entries older than N days (the panel defaults this to 7)
  * bytes - shrink the database file back under N bytes

Only the Python standard library is required. All database work happens on one
background thread over a single connection, so a slow query can never stall a
request and two writers can never race: `append` is a queue put, and the few
read paths (the panel's log view) submit a job and wait for its result.
"""

import os
import queue
import sqlite3
import sys
import threading
import time

import wb_time

# Entries are batched per transaction; a burst of request logs costs one fsync
# instead of one per line. The drain loop also picks up whatever else is
# already queued (reads and clears included), so a pending query is never
# starved behind a busy writer.
_BATCH_MAX = 256
# How often the cheap caps (rows, days) are re-checked, in seconds. Trimming is
# a couple of DELETEs, so this is about not running them on every batch.
_TRIM_INTERVAL = 5.0
# The worker also wakes on this clock when nothing is being logged, so an idle
# gateway still expires old rows instead of leaving an over-cap database until
# the next line happens to arrive.
_IDLE_TICK = 5.0
# The size cap is the expensive one: it may delete in batches and VACUUM, so it
# gets its own, much slower clock.
_TRIM_BYTES_INTERVAL = 30.0
# A single entry's message is stored as-is; this is only a guard against a
# pathological payload (a whole response body logged by mistake) taking the
# file to its cap in one line. 64 KiB of text is far past any real log line.
_MSG_MAX = 64 * 1024
# Bound the queue so a stalled/crashed worker never leaks unbounded memory.
_QUEUE_MAX = 8192

_SCHEMA = """
CREATE TABLE IF NOT EXISTS logs (
    id    INTEGER PRIMARY KEY,
    ts    TEXT NOT NULL,
    time  TEXT NOT NULL,
    level TEXT NOT NULL,
    tag   TEXT NOT NULL,
    msg   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_level ON logs(level);
CREATE INDEX IF NOT EXISTS idx_logs_tag   ON logs(tag);
CREATE INDEX IF NOT EXISTS idx_logs_ts    ON logs(ts);
CREATE INDEX IF NOT EXISTS idx_logs_tag_lower ON logs(LOWER(tag), id);
"""

_COLUMNS = ("id", "ts", "time", "level", "tag", "msg")


class LogStore:
    """Durable backing store for the gateway log ring.

    Lifecycle: construct with the database path, then `configure()` with the
    panel settings. `configure` starts or stops the worker as the switch flips;
    flipping it off leaves the file and its rows alone, so turning it back on
    resumes where it left off.
    """

    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        self._queue = queue.Queue(maxsize=_QUEUE_MAX)
        self._thread = None
        self._enabled = False
        self._caps = {"rows": None, "days": None, "bytes": None}
        self._last_trim = 0.0
        self._last_trim_bytes = 0.0
        self._stats_cache = None
        self._cached_max_id = None
        self._gen = 0

    # -- lifecycle ---------------------------------------------------------
    @property
    def enabled(self):
        return self._enabled

    def configure(self, enabled, max_rows=None, max_days=None, max_bytes=None):
        """Apply the panel's settings; start or stop the worker to match.

        Idempotent and cheap: called on startup and on every settings save.
        """
        thread = None
        with self._lock:
            self._caps = {
                "rows": max_rows if max_rows and max_rows > 0 else None,
                "days": max_days if max_days and max_days > 0 else None,
                "bytes": max_bytes if max_bytes and max_bytes > 0 else None,
            }
            if enabled and not self._enabled:
                self._enabled = True
                self._thread = threading.Thread(
                    target=self._run, name="logstore", daemon=True)
                self._thread.start()
            elif not enabled and self._enabled:
                self._enabled = False
                self._stats_cache = None
                self._cached_max_id = None
                self._gen += 1
                self._enqueue_stop()
                thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)
        return self._enabled

    def close(self):
        """Stop the worker and flush. Safe to call more than once."""
        with self._lock:
            if not self._enabled and self._thread is None:
                return
            self._enabled = False
            self._stats_cache = None
            self._cached_max_id = None
            self._gen += 1
            self._enqueue_stop()
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)

    def _enqueue_stop(self):
        """Deliver the None stop sentinel without blocking even if queue is full."""
        while True:
            try:
                self._queue.put_nowait(None)
                return
            except queue.Full:
                try:
                    dropped = self._queue.get_nowait()
                except queue.Empty:
                    continue
                if isinstance(dropped, tuple) and len(dropped) == 3:
                    self._finish(dropped[2], None, None)

    def _drain_waiters(self):
        """Wake any callers blocked on queued jobs after the worker exits."""
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, tuple) and len(item) == 3:
                self._finish(item[2], None, None)

    # -- writes ------------------------------------------------------------
    def append(self, entry):
        """Queue one entry. Never blocks the request path."""
        if not self._enabled:
            return
        try:
            row_id = int(entry.get("id") or 0)
            row = (
                row_id,
                str(entry.get("ts") or ""),
                str(entry.get("time") or ""),
                str(entry.get("level") or "INFO"),
                str(entry.get("tag") or "system"),
                str(entry.get("msg") or "")[:_MSG_MAX],
            )
        except Exception:
            return
        with self._lock:
            self._gen += 1
            self._stats_cache = None
            if self._cached_max_id is not None and row_id > self._cached_max_id:
                self._cached_max_id = row_id
        try:
            self._queue.put_nowait(("append", row, None))
        except queue.Full:
            pass

    def clear(self):
        """Delete every stored row. Returns True when it was accepted."""
        if not self._enabled:
            return False
        with self._lock:
            self._gen += 1
            self._stats_cache = None
            self._cached_max_id = 0
        self._submit("clear", wait=True)
        return True

    # -- reads -------------------------------------------------------------
    def query(self, limit=200, level="", tag="", search="", since_id=0):
        """Rows matching the panel's filters, shaped like wb_proxy.get_logs."""
        if not self._enabled:
            return None
        if since_id and since_id > 0:
            with self._lock:
                max_id = self._cached_max_id
            if max_id is not None and since_id >= max_id and self._queue.empty():
                return {"total": 0, "logs": [], "max_id": since_id}
        payload = {"limit": limit, "level": level, "tag": tag,
                   "search": search, "since_id": since_id}
        return self._submit("query", payload, wait=True)

    def stats(self):
        """Row count, file size and the stored time span; None when off."""
        if not self._enabled:
            return None
        with self._lock:
            if self._stats_cache is not None:
                return dict(self._stats_cache)
            gen = self._gen
        res = self._submit("stats", wait=True)
        if res is not None:
            with self._lock:
                if self._gen == gen:
                    self._stats_cache = dict(res)
        return res

    def max_id(self):
        """Highest stored id, or 0. Used once on startup to resume numbering.

        Reads on a throwaway connection: the worker may not be running yet, and
        the counter it feeds has to be right before the first line is logged.
        """
        try:
            conn = sqlite3.connect(self.path, timeout=30)
        except Exception:
            return 0
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(_SCHEMA)
            row = conn.execute("SELECT MAX(id) FROM logs").fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        except Exception:
            return 0
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # -- worker ------------------------------------------------------------
    def _submit(self, kind, payload=None, wait=False, timeout=8.0):
        fut = {"event": threading.Event(), "result": None, "error": None}
        with self._lock:
            if not self._enabled:
                return None
            try:
                self._queue.put_nowait((kind, payload, fut))
            except queue.Full:
                return None
        if not wait:
            return True
        if not fut["event"].wait(timeout):
            return None
        if fut["error"] is not None:
            raise fut["error"]
        return fut["result"]

    def _connect(self):
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30)
        # auto_vacuum has to be set before the first table exists; on a database
        # that already has one it is a no-op and the size cap falls back to a
        # full VACUUM, which still gets the file back under the cap.
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        # Every statement runs on this one thread - writes, reads and trims are
        # serialised through the queue - so there is no reader/writer race to
        # solve, and the rollback journal keeps "file size" meaning the size of
        # the single file the operator set a cap on (WAL would park the newest
        # rows in a sidecar that the cap never shrinks).
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-4000")
        conn.executescript(_SCHEMA)
        conn.commit()
        return conn

    def _run(self):
        conn = None
        try:
            conn = self._connect()
            self._loop(conn)
        except Exception as exc:
            try:
                sys.stderr.write("[wb_logstore] ERROR: worker exited: %s\n" % exc)
            except Exception:
                pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            with self._lock:
                if self._thread is threading.current_thread():
                    self._enabled = False
                    self._thread = None
                    self._stats_cache = None
                    self._cached_max_id = None
                    self._gen += 1
            self._drain_waiters()

    def _loop(self, conn):
        try:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM logs").fetchone()
            db_max = int(row[0]) if row and row[0] is not None else 0
            with self._lock:
                if self._cached_max_id is None or db_max > self._cached_max_id:
                    self._cached_max_id = db_max
        except Exception:
            pass
        stop = False
        while not stop:
            try:
                first = self._queue.get(timeout=_IDLE_TICK)
            except queue.Empty:
                # 空闲也要按节奏裁剪：没有新日志不代表旧日志可以一直留着。
                self._maybe_trim(conn)
                continue
            if first is None:
                break
            batch = [first]
            while len(batch) < _BATCH_MAX:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    stop = True
                    break
                batch.append(nxt)
            dirty = False
            pending_appends = []

            def flush_appends():
                nonlocal dirty
                if not pending_appends:
                    return
                rows_to_write = list(pending_appends)
                pending_appends.clear()
                sql_ins = (
                    "INSERT OR REPLACE INTO logs"
                    " (id, ts, time, level, tag, msg)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                )
                try:
                    conn.executemany(sql_ins, rows_to_write)
                    written = rows_to_write
                except Exception:
                    written = []
                    for row in rows_to_write:
                        try:
                            conn.execute(sql_ins, row)
                            written.append(row)
                        except Exception:
                            pass
                if written:
                    max_seen = max(row[0] for row in written)
                    with self._lock:
                        if self._cached_max_id is None or max_seen > self._cached_max_id:
                            self._cached_max_id = max_seen
                    dirty = True

            for kind, payload, fut in batch:
                try:
                    if kind == "append":
                        pending_appends.append(payload)
                    elif kind == "query":
                        flush_appends()
                        self._finish(fut, self._query(conn, **payload))
                    elif kind == "stats":
                        flush_appends()
                        self._finish(fut, self._stats(conn))
                    elif kind == "clear":
                        pending_appends.clear()
                        conn.execute("DELETE FROM logs")
                        dirty = True
                        self._finish(fut, True)
                except Exception as exc:
                    if fut is not None:
                        self._finish(fut, None, exc)
            flush_appends()
            if dirty:
                conn.commit()
                self._maybe_trim(conn)
            elif any(fut is not None for _k, _p, fut in batch):
                # A read-only batch still may have started an implicit
                # transaction; leaving it open would hold a read lock.
                conn.commit()
        try:
            conn.commit()
        except Exception:
            pass

    @staticmethod
    def _finish(fut, result, error=None):
        if fut is None:
            return
        fut["result"] = result
        fut["error"] = error
        fut["event"].set()

    # -- queries -----------------------------------------------------------
    def _query(self, conn, limit=200, level="", tag="", search="", since_id=0):
        where, args = [], []
        if since_id and since_id > 0:
            where.append("id > ?")
            args.append(since_id)
        if level:
            where.append("level = ?")
            args.append(level.upper())
        if tag:
            where.append("LOWER(tag) = ?")
            args.append(tag.lower())
        if search:
            where.append("(instr(LOWER(msg), ?) > 0 OR instr(LOWER(tag), ?) > 0)")
            needle = search.lower()
            args.extend([needle, needle])
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        bounded = limit and limit > 0
        newest_first = bounded and not since_id
        sql = "SELECT %s FROM logs%s ORDER BY id" % (", ".join(_COLUMNS), clause)
        if newest_first:
            sql += " DESC"
        if bounded:
            sql += " LIMIT ?"
        cursor = conn.execute(sql, args + [int(limit)] if bounded else args)
        items = [dict(zip(_COLUMNS, row)) for row in cursor]
        if newest_first:
            items.reverse()
        # A short page or an unlimited export already gives the exact count.
        total = len(items)
        if bounded and total == int(limit):
            total = conn.execute("SELECT COUNT(*) FROM logs" + clause, args).fetchone()[0]
        max_id = items[-1]["id"] if items else (since_id or 0)
        return {"total": total, "logs": items, "max_id": max_id}

    def _stats(self, conn):
        row = conn.execute("SELECT COUNT(*), MIN(ts), MAX(ts) FROM logs").fetchone()
        return {
            "rows": int(row[0] or 0),
            "oldest": row[1] or "",
            "newest": row[2] or "",
            "bytes": self._size(),
            "path": self.path,
        }

    # -- retention ---------------------------------------------------------
    def _maybe_trim(self, conn):
        now = time.time()
        if now - self._last_trim >= _TRIM_INTERVAL:
            self._last_trim = now
            try:
                self._trim(conn)
            except Exception:
                pass
        if now - self._last_trim_bytes >= _TRIM_BYTES_INTERVAL:
            self._last_trim_bytes = now
            cap = self._caps.get("bytes")
            if cap:
                try:
                    self._trim_bytes(conn, cap)
                except Exception:
                    pass

    def _trim(self, conn):
        """Apply the row and age caps. Both are cheap DELETEs."""
        before = conn.total_changes
        days = self._caps.get("days")
        if days:
            cutoff = wb_time.iso_seconds(time.time() - days * 86400)
            conn.execute("DELETE FROM logs WHERE ts < ?", (cutoff,))
        rows_cap = self._caps.get("rows")
        if rows_cap:
            total = conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
            if total > rows_cap:
                self._delete_oldest(conn, total - int(rows_cap))
        conn.commit()
        if conn.total_changes != before:
            with self._lock:
                self._gen += 1
                self._stats_cache = None

    @staticmethod
    def _delete_oldest(conn, count):
        # IDs can have gaps after age-based pruning. Locate the cutoff by
        # position and delete a range without building a temporary ID list.
        conn.execute(
            "DELETE FROM logs WHERE id <= "
            "(SELECT id FROM logs ORDER BY id LIMIT 1 OFFSET ?)", (count - 1,))

    def _trim_bytes(self, conn, cap):
        """Delete oldest-first, then rebuild, until the file is under `cap`.

        Estimates how many rows to drop from the average row size and rebuilds
        once, rather than shrinking a page at a time: incremental_vacuum frees
        one page per pass here, which on a database of this size would need
        thousands of passes. A second pass covers an estimate that came in
        under, and the loop stops as soon as the file fits.
        """
        size = self._size()
        if size <= cap:
            return
        # Aim below the cap so the next writes do not trip it immediately.
        target = max(1, int(cap * 0.85))
        for _ in range(4):
            total = conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
            if total <= 0:
                break
            avg = max(1.0, size / float(total))
            keep = max(1, int(target / avg))
            drop = total - keep
            if drop <= 0:
                break
            self._delete_oldest(conn, drop)
            conn.commit()
            with self._lock:
                self._gen += 1
                self._stats_cache = None
            try:
                conn.execute("VACUUM")
                conn.commit()
            except Exception:
                break
            new_size = self._size()
            if new_size >= size:
                break
            size = new_size
            if size <= cap:
                break

    def _size(self):
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return total

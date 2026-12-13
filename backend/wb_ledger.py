"""SQLite primary usage storage. Legacy readers see a seekable, read-only view."""
import gzip
import io
import json
import math
import os
import secrets
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from collections import namedtuple

_FileStat = namedtuple("_FileStat", "st_size st_mtime_ns st_ino st_dev")

NAME = "ledger.sqlite3"
APP = 0x57424C31
AUX = ("pricing-policies.jsonl", "pricing-timeline.jsonl", "limit-events.jsonl",
       "activity_history.jsonl", "external-api.jsonl", "estimate-daily.json",
       "task-progress.json")
RUNTIME = ("model_windows.json", "quota_scan.json", "output_probes.json", "model.json")
MEDIA = ("tasks.json", "video-prices.json", "image-prices.json")
CURRENT = None


def store(path):
    db = CURRENT
    if db is not None and os.path.abspath(os.fspath(path)) == db.path:
        return db
    return None


def auxiliary(path):
    db = CURRENT
    if db and os.path.basename(path) in RUNTIME and os.path.abspath(os.path.dirname(path)) == db.accounts_dir:
        return db
    if db and os.path.basename(path) in MEDIA and os.path.abspath(os.path.dirname(path)) == db.media_dir:
        return db
    if db and os.path.basename(path) in AUX and os.path.abspath(os.path.dirname(path)) == db.directory:
        return db
    return None


def stat(path):
    db = auxiliary(path)
    if not db:
        return os.stat(path)
    with db.connect() as cx:
        size, stamp = cx.execute("SELECT sum(length(data)),max(stamp) FROM extra WHERE name=?",
                                 (os.path.basename(path),)).fetchone()
    if size is None:
        raise FileNotFoundError(path)
    return _FileStat(st_size=size, st_mtime_ns=stamp, st_ino=1, st_dev=0)


@contextmanager
def data_file(path, mode="r", encoding=None, **kwargs):
    db = auxiliary(path)
    if not db:
        with open(path, mode, encoding=encoding, **kwargs) as f:
            yield f
        return
    name = os.path.basename(path)
    if "w" in mode:
        with rewrite(path, None) as f:
            yield f
        return
    if "a" in mode:
        buf = io.StringIO()
        yield buf
        with db.connect(True) as cx:
            cx.execute("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                       (name, buf.getvalue().encode(), time.time_ns()))
        return
    with db.connect() as cx:
        rows = cx.execute("SELECT data FROM extra WHERE name=? ORDER BY id", (name,))
        raw = b"".join(r[0] for r in rows)
    if not raw:
        raise FileNotFoundError(path)
    with io.BytesIO(raw) as f:
        yield f if "b" in mode else io.TextIOWrapper(f, encoding=encoding or "utf8", **kwargs)


@contextmanager
def rewrite(path, tmp, **kwargs):
    db = auxiliary(path)
    if not db:
        with open(tmp, "w", encoding="utf-8", **kwargs) as fh:
            yield fh
        if os.path.basename(path) == "external-api.jsonl":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return
    buf = io.StringIO()
    yield buf
    name = os.path.basename(path)
    with db.connect(True) as cx:
        cx.execute("DELETE FROM extra WHERE name=?", (name,))
        cx.execute("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                   (name, buf.getvalue().encode(), time.time_ns()))


def _meta(cx):
    state = cx.execute("SELECT state FROM metadata WHERE id=1").fetchone()
    if not state:
        raise ValueError("missing ledger metadata")
    return json.loads(state[0])


def _save(cx, state):
    cx.execute("INSERT OR REPLACE INTO metadata VALUES(1,?)", (json.dumps(state),))


def _blank():
    return dict(offset=0, rows=0, requests=0, tokens=0, credit=0.0, legacy=False,
                skipped=0, generation=secrets.randbits(60), archived=0)


def _insert(cx, state, row, raw, archived=False):
    import wb_usage_sqlite as sql
    if archived:
        idx = state["archived"] - 2**62
        state["archived"] += 1
    else:
        state["offset"] += len(raw)
        state["rows"] += 1
        idx = state["offset"]
    outcome = row.get("outcome") or ("failed" if row.get("error") else "completed")
    event = sql._event(idx, row, raw, outcome)
    cx.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", event)
    if not row.get("error"):
        cx.execute(sql._ADD, (event[3] or "(unattributed)", event[4] or "?", idx, *event[7:13]))
    state["legacy"] |= not bool(event[2])
    state["requests"] += event[7]
    state["tokens"] += event[12]
    state["credit"] += event[13]


def _verify(cx):
    if cx.execute("PRAGMA application_id").fetchone()[0] != APP:
        raise ValueError("not a WorkBuddy ledger")
    if cx.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("unsupported ledger schema")
    if cx.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("ledger integrity check failed")
    state = _meta(cx)
    counts = cx.execute("""SELECT count(*),coalesce(sum(id>0),0),coalesce(sum(n),0),
        coalesce(sum(total_tokens),0),total(credit),coalesce(sum(CASE WHEN id>0 THEN length(raw) END),0)
        FROM events""").fetchone()
    if (counts[:4] != (state["rows"] + state["archived"], state["rows"],
                       state["requests"], state["tokens"]) or counts[5] != state["offset"]
            or not math.isclose(counts[4], state["credit"], abs_tol=1e-7)):
        raise ValueError("ledger reconciliation failed")
    return state


def _create(cx):
    import wb_usage_sqlite as sql
    cx.executescript(sql._SCHEMA + """
        CREATE TABLE metadata(id INTEGER PRIMARY KEY,state TEXT NOT NULL);
        CREATE TABLE extra(id INTEGER PRIMARY KEY,name TEXT,data BLOB,stamp INTEGER);
        CREATE INDEX extra_name ON extra(name,id);
        PRAGMA user_version=1;""")
    cx.execute("PRAGMA application_id=%d" % APP)
    for field in ("realm", "account", "model", "key", "outcome"):
        cx.execute(f"CREATE INDEX event_{field} ON events({field},id)")


def validate(file):
    with closing(sqlite3.connect(Path(file).resolve().as_uri() + "?mode=ro&immutable=1",
                                 uri=True)) as cx:
        cx.execute("PRAGMA trusted_schema=OFF")
        schema = "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        with closing(sqlite3.connect(":memory:")) as expected:
            _create(expected)
            if cx.execute(schema).fetchall() != expected.execute(schema).fetchall():
                raise ValueError("unexpected ledger schema")
        state = _verify(cx)
        end = 0
        for idx, raw in cx.execute("SELECT id,raw FROM events ORDER BY id"):
            if not isinstance(raw, bytes) or not isinstance(json.loads(raw), dict):
                raise ValueError("invalid event")
            if idx > 0:
                end += len(raw)
                if end != idx or not raw.endswith(b"\n"):
                    raise ValueError("invalid event offset")
        return state


def runtime_files(accounts):
    if accounts:
        for name in RUNTIME:
            file = Path(accounts) / name
            if file.is_file() and not file.is_symlink():
                # Some older builds also allowed arbitrary UID-based filenames.
                payload = json.loads(file.read_bytes())
                if isinstance(payload, dict) and not any(isinstance(payload.get(k), str)
                        for k in ("uid", "access_token", "refresh_token")):
                    yield file


def convert(directory, progress=None, accounts=None):
    """Build in the same directory and publish only a fully verified database."""
    import wb_usage_sqlite as sql
    import wb_usage_io as journal
    base = Path(directory)
    base.mkdir(parents=True, exist_ok=True)
    target = base / NAME
    if target.exists():
        raise ValueError("ledger exists")
    path = str(base / "usage.jsonl")
    stamp = sql._stamp(path)
    state = _blank()
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        staging = Path(tmp) / NAME
        with closing(sqlite3.connect(str(staging))) as cx:
            _create(cx)
            cx.execute("BEGIN IMMEDIATE")
            if stamp[2]:
                with gzip.open(journal.pruned_path(path), "rb") as archived:
                    for raw in archived:
                        if raw.strip():
                            _insert(cx, state, json.loads(raw), raw, True)
            next_percent = 10
            if stamp[0][0]:
                with journal.open_log(path) as src:
                    for raw in src:
                        if not raw.strip():
                            continue
                        row = json.loads(raw)
                        _insert(cx, state, row, raw if raw.endswith(b"\n") else raw + b"\n")
                        if progress and state["offset"] * 100 >= next_percent * stamp[0][0]:
                            progress("SQLite import %d%%" % min(99, state["offset"] * 100 // stamp[0][0]))
                            next_percent = (state["offset"] * 100 // stamp[0][0] // 10 + 1) * 10
            for file in [*(base / key for key in AUX), *runtime_files(accounts)]:
                name = file.name
                if file.is_file():
                    with file.open("rb") as src:
                        cx.executemany("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                                       ((name, data, time.time_ns()) for data in
                                        iter(lambda: src.read(1024*1024), b"")))
            if stamp[0][0] or stamp[2]:
                state["conversion"] = dict(id=secrets.token_hex(12), phase="complete",
                                           requests=state["requests"], skipped=0)
            _save(cx, state)
            cx.commit()
            if progress:
                progress("SQLite verifying %d rows" % state["rows"])
            _verify(cx)
        if stamp != sql._stamp(path) or target.exists():
            raise ValueError("source changed during conversion")
        os.chmod(staging, 0o600)
        os.replace(staging, target)
        if progress:
            progress("SQLite conversion complete: %d rows" % state["rows"])
    return state


def retire_legacy(directory, accounts=None):
    """Keep a private rollback copy outside the active data and export paths."""
    base = Path(directory)
    for source in runtime_files(accounts):
        previous = source.parent / ".wb-data-backup" / "before-sqlite"
        previous.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not (previous / source.name).exists():
            os.replace(source, previous / source.name)
    for name in (*AUX, "usage.jsonl", "usage.jsonl.segments", "usage.jsonl.pruned.gz",
                 "usage.sqlite3", "usage.sqlite3-wal", "usage.sqlite3-shm",
                 "usage-index-fresh.json", "usage-recent-index.json", "usage-summary.json",
                 *(p.name for p in base.glob("usage-aggregate-cache*.json"))):
        source = base / name
        if source.exists():
            previous = base / ".wb-data-backup" / "before-sqlite"
            previous.mkdir(mode=0o700, parents=True, exist_ok=True)
            if (previous / name).exists():
                raise ValueError("legacy data conflicts with existing rollback copy")
            os.replace(source, previous / name)


class Reader(io.RawIOBase):
    """Byte offsets are event end positions. Hold one consistent WAL read view."""
    def __init__(self, ledger):
        self.cx = ledger.connection()
        self.cx.execute("BEGIN")
        self.size = _meta(self.cx)["offset"]
        self.pos = 0
        self.cursor = None
        self.block = b""

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        pos = (0, self.pos, self.size)[whence] + offset
        if pos < 0:
            raise ValueError("negative position")
        if pos != self.pos:
            self.cursor = None
            self.block = b""
            self.pos = pos
        return pos

    def readinto(self, buffer):
        n = 0
        while n < len(buffer) and self.pos < self.size:
            if not self.block:
                if self.cursor is None:
                    self.cursor = self.cx.execute(
                        "SELECT id,raw FROM events WHERE id>? ORDER BY id", (self.pos,))
                item = self.cursor.fetchone()
                if not item:
                    raise OSError("missing ledger event")
                end, raw = item
                self.block = memoryview(raw)[-(end-self.pos):]
                if not self.block:
                    raise OSError("invalid ledger offset")
            count = min(len(self.block), len(buffer)-n)
            buffer[n:n+count] = self.block[:count]
            self.block = self.block[count:]
            self.pos += count
            n += count
        return n

    def close(self):
        if hasattr(self, "cx"):
            self.cx.close()
        super().close()


class Ledger:
    primary = True

    def __init__(self, directory, realm_for, accounts=None):
        self.directory = os.path.abspath(directory)
        self.path = os.path.join(self.directory, "usage.jsonl")
        self.file = os.path.join(self.directory, NAME)
        self.realm_for = realm_for
        self.accounts_dir = os.path.abspath(accounts) if accounts else None
        self.media_dir = None
        self.anchor = None
        with closing(self.connection()) as cx:
            if cx.execute("PRAGMA application_id").fetchone()[0] != APP:
                raise ValueError("invalid ledger")
            if cx.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("unsupported ledger schema")
            _meta(cx)
            cx.execute("PRAGMA journal_mode=WAL")

    def bind_media(self, directory):
        self.media_dir = os.path.abspath(directory)
        with self.connect(True) as cx:
            state = _meta(cx)
            if state.get("media_imported"):
                return
            for name in MEDIA:
                path = Path(directory) / name
                if path.is_file() and not path.is_symlink():
                    cx.execute("INSERT INTO extra(name,data,stamp) VALUES(?,?,?)",
                               (name, path.read_bytes(), time.time_ns()))
            state["media_imported"] = True
            _save(cx, state)

    def connection(self):
        cx = sqlite3.connect(Path(self.file).as_uri()+"?mode=rw", uri=True, timeout=10)
        cx.execute("PRAGMA trusted_schema=OFF")
        return cx

    @contextmanager
    def connect(self, write=False):
        with closing(self.connection()) as cx, cx:
            cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield cx

    def append(self, raw):
        row = json.loads(raw)
        with self.connect(True) as cx:
            state = _meta(cx)
            _insert(cx, state, row, raw)
            _save(cx, state)
        return len(raw)

    def key(self):
        with self.connect() as cx:
            state = _meta(cx)
            return state["offset"], APP, state["generation"]

    def pruned_stamp(self):
        with self.connect() as cx:
            state = _meta(cx)
            return (APP, state["generation"], state["archived"], 0, 0) if state["archived"] else None

    def archived(self):
        with self.connect() as cx:
            for raw, in cx.execute("SELECT raw FROM events WHERE id<0 ORDER BY id"):
                yield json.loads(raw)

    def open(self, mode, encoding):
        binary = io.BufferedReader(Reader(self), buffer_size=65536)
        return binary if mode == "rb" else io.TextIOWrapper(binary, encoding=encoding or "utf8")

    def cache_key(self):
        return self.key()

    def read(self, query, *args):
        with self.connect() as cx:
            state = _meta(cx)
            if state["legacy"]:
                cx.create_function("legacy_realm", 2, lambda a, m: self.realm_for(
                    {"account": a, "model": m}))
            return query(cx, state, *args)

    def status(self):
        with self.connect() as cx:
            state = _meta(cx)
        return dict(state="ready", primary=True, conversion=state.get("conversion"), rows=state["rows"], skipped=0,
                    last_sync=os.stat(self.file).st_mtime, db_bytes=self.disk()["total_bytes"])

    def disk(self):
        size = os.path.getsize(self.file)
        try:
            size += os.path.getsize(self.file+"-wal")
        except FileNotFoundError:
            pass
        return dict(active_bytes=size, segments_bytes=0, pruned_bytes=0, total_bytes=size)

    def keep_open(self):
        # Avoid checkpointing and reopening WAL files after every short request.
        if self.anchor is None:
            self.anchor = self.connection()

    def close(self):
        if self.anchor is not None:
            self.anchor.close()
            self.anchor = None

    def prune(self, keep_days, keep_rows, now, aggregator):
        before = self.disk()["total_bytes"]
        cutoff = (time.time() if now is None else now) - keep_days * 86400
        with self.connect(True) as cx:
            state = _meta(cx)
            conditions, params = [], []
            if keep_days:
                conditions.append("at<?")
                params.append(cutoff)
            if keep_rows:
                conditions.append("id < (SELECT id FROM events WHERE id>0 ORDER BY id DESC LIMIT 1 OFFSET ?)")
                params.append(keep_rows-1)
            where = " OR ".join(conditions) or "0"
            for raw, in cx.execute("SELECT raw FROM events WHERE id<0 ORDER BY id"):
                aggregator.add(json.loads(raw))
            dropped = 0
            for raw, in cx.execute("SELECT raw FROM events WHERE id>0 AND ("+where+")", params):
                aggregator.add(json.loads(raw))
                dropped += 1
            if dropped:
                cx.execute("CREATE TEMP TABLE kept AS SELECT id,raw FROM events WHERE id>0 AND NOT ("+where+")", params)
                cx.execute("DELETE FROM events")
                cx.execute("DELETE FROM account_totals")
                state = _blank()
                for row in aggregator.rows():
                    _insert(cx, state, row, json.dumps(row).encode(), True)
                for raw, in cx.execute("SELECT raw FROM kept ORDER BY id"):
                    _insert(cx, state, json.loads(raw), raw)
                _save(cx, state)
                _verify(cx)
        after = self.disk()["total_bytes"]
        return dict(ok=True, skipped=not conditions, pruned_rows=dropped, kept_rows=state["rows"],
                    before_bytes=before, after_bytes=after, freed_bytes=max(0,before-after))

"""Local WorkBuddy credit estimate shared by classic inference paths.

USD catalogue prices are deliberately excluded. Missing history yields zero
so the caller can use its configured per-request fallback and log a warning.
"""
from collections import OrderedDict
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import threading
import time

import wb_usage_io

_lock = threading.Lock()
_cache = OrderedDict()
_MAX_ROWS = 64
_TAIL_BYTES = 2 << 20


def _sample(row, realm, model):
    if (not isinstance(row, dict) or row.get("realm") != realm or row.get("model") != model
            or row.get("kind") not in (None, "", "chat") or row.get("usage_missing")
            or row.get("error") or row.get("outcome", "completed") != "completed"
            or "_agg" in row or "_agg_count" in row):
        return 0
    try:
        tokens = float(row.get("total_tokens") or 0)
        if not tokens:
            tokens = float(row.get("prompt_tokens") or 0) + float(row.get("completion_tokens") or 0)
        paid = float(row.get("credit") or 0)
        if tokens > 0 and paid > 0 and math.isfinite(tokens) and math.isfinite(paid):
            return paid / tokens
    except (ValueError, TypeError, OverflowError):
        pass
    return 0


def _recent(db, journal, realm, model):
    if db.is_file():
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.15)) as cx:
            # The primary ledger has an index on model. Bound raw decoding
            # even for a model with nothing but paid non-chat events.
            for raw, in cx.execute(
                    "SELECT raw FROM events "
                    "WHERE id>0 AND n=1 AND model=? AND +realm=? "
                    "AND +outcome='completed' AND +credit>0 ORDER BY id DESC LIMIT 512",
                    (model, realm)):
                yield raw
        return
    path = str(journal)
    size = wb_usage_io.log_key(path)[0]
    if not size:
        return
    with wb_usage_io.open_log(path) as stream:
        offset = max(0, size - _TAIL_BYTES)
        stream.seek(offset)
        lines = stream.read(size - offset).split(b"\n")
        yield from reversed(lines[1 if offset else 0:-1])


def _rate(directory, realm, model):
    db, journal = directory / "ledger.sqlite3", directory / "usage.jsonl"
    key = (directory, realm, model)
    # A newly settled high-price request must invalidate a cached miss.
    def stamp(path):
        try:
            info = path.stat()
            return (info.st_ino, info.st_size, info.st_mtime_ns)
        except OSError:
            return None
    revision = (stamp(db), stamp(directory / "ledger.sqlite3-wal"), stamp(journal))
    now = time.monotonic()
    with _lock:
        cached = _cache.get(key)
        if cached and cached[0] > now and cached[2] == revision:
            return cached[1]
    rates = []
    try:
        with closing(_recent(db, journal, realm, model)) as items:
            for raw in items:
                try:
                    rate = _sample(json.loads(raw), realm, model)
                except (ValueError, TypeError, RecursionError):
                    continue
                if rate:
                    rates.append(rate)
                    if len(rates) == _MAX_ROWS:
                        break
    except (OSError, sqlite3.Error, ValueError):
        return 0
    result = max(rates, default=0)
    with _lock:
        _cache[key] = (now + 5, result, revision)
        _cache.move_to_end(key)
        while len(_cache) > 128:
            _cache.popitem(last=False)
    return result


def estimate(usage_dir, realm, model, body):
    """Estimate credits from a conservative byte count plus the output budget."""
    if not usage_dir or not realm or not model or not isinstance(body, dict):
        return 0
    rate = _rate(Path(usage_dir).resolve(), realm, model)
    if not rate:
        return 0
    output = 0
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        value = body.get(key)
        if type(value) in (int, float) and 0 < value <= 1_000_000_000:
            output = max(output, int(value))
    raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    cost = (len(raw) + (output or 4096)) * rate
    return cost if math.isfinite(cost) else 0

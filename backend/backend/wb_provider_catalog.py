# -*- coding: utf-8 -*-
"""Persist discovered provider chat models for the Go disk dispatcher.

The Go gateway owns admission in standalone mode and reads account directories
from disk.  Provider discovery only lives in Python memory, so persist the
routable model IDs next to the account files and let the existing disk watcher
pick the change up.
"""

import json
import os
import tempfile
import threading
import time


CATALOG_FILE = "provider-catalog.json"
VERSION = 1
MAX_MODELS = 512
MAX_ACCOUNTS = 256
MAX_ID_LEN = 128

_LOCK = threading.RLock()


def _safe_text(value, limit=MAX_ID_LEN):
    return (isinstance(value, str) and 0 < len(value) <= limit
            and value.isascii() and value.isprintable()
            and value.strip() == value and not any(c.isspace() for c in value))


def _safe_uid(value):
    return _safe_text(value)


def _safe_model(value):
    return _safe_text(value) and not any(c in value for c in "*?[]")


def _clean_models(models):
    out = []
    seen = set()
    if isinstance(models, (str, bytes, dict)):
        return out
    for item in models or ():
        mid = item.get("id") if isinstance(item, dict) else item
        if not _safe_model(mid):
            continue
        key = mid.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(mid)
        if len(out) >= MAX_MODELS:
            break
    return out


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        return {}
    accounts = doc.get("accounts")
    if not isinstance(accounts, dict):
        return {}
    out = {}
    for uid, row in list(accounts.items())[:MAX_ACCOUNTS]:
        if not _safe_uid(uid) or not isinstance(row, dict):
            continue
        models = _clean_models(row.get("models"))
        if not models:
            continue
        fetched = row.get("fetched_at")
        if isinstance(fetched, bool) or not isinstance(fetched, (int, float)) or fetched <= 0:
            fetched = 0
        out[uid] = {"fetched_at": int(fetched), "models": models}
    return out


def save_models(folder, uid, models, now=None):
    """Atomically persist one account's routable chat model IDs.

    Returns True when the catalog already matches or was written, False when
    there is nothing safe to persist.  Unchanged lists do not touch the file,
    so periodic discovery does not trigger repeated Go policy reloads.
    """
    if not isinstance(folder, str) or not folder or not _safe_uid(uid):
        return False
    cleaned = _clean_models(models)
    if not cleaned:
        return False
    path = os.path.join(folder, CATALOG_FILE)
    now_ms = int((time.time() if now is None else now) * 1000)
    with _LOCK:
        accounts = _read(path)
        existing = accounts.get(uid)
        if existing and existing.get("models") == cleaned:
            return True
        accounts[uid] = {"fetched_at": max(0, now_ms), "models": cleaned}
        if len(accounts) > MAX_ACCOUNTS:
            newest = sorted(
                accounts.items(),
                key=lambda kv: kv[1].get("fetched_at", 0),
                reverse=True,
            )[:MAX_ACCOUNTS]
            accounts = dict(newest)
            accounts[uid] = {"fetched_at": max(0, now_ms), "models": cleaned}
        doc = {
            "version": VERSION,
            "updated_at": max(0, now_ms),
            "accounts": {
                key: {
                    "fetched_at": int(accounts[key].get("fetched_at") or 0),
                    "models": list(accounts[key]["models"]),
                }
                for key in sorted(accounts)
            },
        }
        raw = (json.dumps(doc, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        os.makedirs(folder, exist_ok=True)
        fd = None
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=".provider-catalog.", suffix=".tmp", dir=folder)
            with os.fdopen(fd, "wb") as fh:
                fd = None
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            tmp = None
            return True
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

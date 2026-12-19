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


def _clean_metadata_entry(row):
    if not isinstance(row, dict):
        return {}
    out = {}
    for key in ("name", "vendor", "description", "descriptionEn", "descriptionZh"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()[:512]
    for key in ("maxInputTokens", "maxOutputTokens"):
        val = row.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) > 0:
            out[key] = int(val)
    for key in ("supportsImages", "supportsToolCall", "supportsReasoning", "onlyReasoning"):
        if key in row and isinstance(row.get(key), bool):
            out[key] = bool(row[key])
    reasoning = row.get("reasoning")
    if isinstance(reasoning, dict):
        r_clean = {}
        efforts = reasoning.get("supportedEfforts")
        if isinstance(efforts, list):
            clean_efforts = [str(e).strip() for e in efforts if isinstance(e, str) and e.strip()][:16]
            if clean_efforts:
                r_clean["supportedEfforts"] = clean_efforts
        raw_levels = reasoning.get("rawLevels")
        if isinstance(raw_levels, list):
            clean_raw = [str(e).strip() for e in raw_levels if isinstance(e, str) and e.strip()][:16]
            if clean_raw:
                r_clean["rawLevels"] = clean_raw
        for key in ("effort", "defaultEffort"):
            val = reasoning.get(key)
            if isinstance(val, str) and val.strip():
                r_clean[key] = val.strip()[:64]
        if "canDisableThinking" in reasoning and isinstance(reasoning.get("canDisableThinking"), bool):
            r_clean["canDisableThinking"] = bool(reasoning["canDisableThinking"])
        if r_clean:
            out["reasoning"] = r_clean
    return out


def _clean_metadata_map(metadata):
    if not isinstance(metadata, dict):
        return {}
    out = {}
    for k, v in list(metadata.items())[:MAX_MODELS]:
        if not isinstance(k, str) or not k.strip() or len(k.strip()) > MAX_ID_LEN:
            continue
        cleaned = _clean_metadata_entry(v)
        if cleaned:
            out[k.strip().lower()] = cleaned
    return out


def _read_full(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}, {}
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        return {}, {}
    accounts = doc.get("accounts")
    out = {}
    if isinstance(accounts, dict):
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
    return out, _clean_metadata_map(doc.get("metadata"))


def _read(path):
    return _read_full(path)[0]


def save_models(folder, uid, models, now=None, metadata=None):
    """Atomically persist one account's routable chat model IDs and optional metadata.

    Returns True when the catalog already matches or was written, False when
    there is nothing safe to persist.  Unchanged lists/metadata do not touch the
    file, so periodic discovery does not trigger repeated Go policy reloads.
    """
    if not isinstance(folder, str) or not folder or not _safe_uid(uid):
        return False
    cleaned = _clean_models(models)
    if not cleaned:
        return False
    clean_meta = _clean_metadata_map(metadata)
    path = os.path.join(folder, CATALOG_FILE)
    now_ms = int((time.time() if now is None else now) * 1000)
    with _LOCK:
        accounts, existing_meta = _read_full(path)
        merged_meta = dict(existing_meta)
        if clean_meta:
            merged_meta.update(clean_meta)
        existing = accounts.get(uid)
        if existing and existing.get("models") == cleaned and merged_meta == existing_meta:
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
        if merged_meta:
            doc["metadata"] = merged_meta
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

"""First-login migration. Only a drained, offline launcher may convert a journal."""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import threading

import wb_data_backup as backup
import wb_ledger
import wb_upgrade as gate
import wb_usage_io

_LOCK = threading.RLock()
_FIELDS = ("state", "phase", "reason", "accounts", "storage", "backup", "requests",
           "tokens", "credit", "total", "processed", "percent")
_HANDOFF = 73
REPO_PROFILE = "hub"
CHOICE_POLICY = "v1"


def recommended_engine():
    return "python" if REPO_PROFILE == "hub" else "go"


def _path(accounts):
    return gate._control(accounts) / "wizard-v1.json"


def _choice_path(accounts):
    return gate._control(accounts) / "engine-choice-v1.json"


def read_confirmed(accounts):
    file = _choice_path(accounts)
    if not file.exists():
        return None
    if backup._link(file.lstat()) or backup._link(file.parent.lstat()):
        return None
    try:
        data = json.loads(file.read_bytes())
    except (ValueError, OSError):
        return None
    if not isinstance(data, dict) or data.get("policy") != CHOICE_POLICY:
        return None
    if data.get("engine") not in ("python", "go"):
        return None
    return data


def write_confirmed(accounts, engine, storage="sqlite"):
    if engine not in ("python", "go"):
        raise ValueError("invalid confirmed engine")
    target = _choice_path(accounts)
    backup._private_dir(target.parent)
    payload = {"policy": CHOICE_POLICY, "engine": engine,
               "storage": "sqlite" if storage == "sqlite" else "jsonl"}
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as out:
            json.dump(payload, out, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
        wb_usage_io._sync_directory(target.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return payload


def is_confirmed(accounts):
    choice = read_confirmed(accounts)
    if choice:
        return True, choice["engine"]
    try:
        state = _read(accounts)
    except Exception:
        return False, None
    if state and state.get("state") in ("kept", "closed"):
        engine = state.get("target") or ("python" if state["state"] == "kept" else "go")
        if engine in ("python", "go"):
            return True, engine
    return False, None


def _read(accounts):
    file = _path(accounts)
    if not file.exists():
        return None
    if backup._link(file.lstat()) or backup._link(file.parent.lstat()):
        raise gate.Blocked("settings")
    state = json.loads(file.read_bytes())
    if not isinstance(state, dict) or state.get("state") not in (
            "offer", "later", "kept", "running", "done", "failed", "closed"):
        raise gate.Blocked("settings")
    return state


def _write(accounts, state):
    target = _path(accounts)
    backup._private_dir(target.parent)
    fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as out:
            json.dump(state, out, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
        wb_usage_io._sync_directory(target.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _public(state):
    data = {k: state[k] for k in _FIELDS}
    if data["state"] == "running":
        data["job"] = state["job"]
    return data


def _account_count(accounts):
    from wb_accounts import NON_ACCOUNT_FILES
    count = 0
    for file in Path(accounts).glob("*.json"):
        if file.name in NON_ACCOUNT_FILES or file.is_symlink():
            continue
        try:
            data = json.loads(file.read_bytes())
            count += int(isinstance(data, dict) and bool(data.get("uid")))
        except (ValueError, OSError):
            continue
    return count


def _is_go(accounts, usage, cfg):
    if cfg.get("gateway_engine") == "go":
        return True
    path = usage / wb_ledger.NAME
    if not path.is_file():
        return False
    # M20.5 persists its independent writer epoch even without any Chat calls.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return bool(db.execute("SELECT 1 FROM extra WHERE name IN "
                               "('hybrid_epoch','hybrid_settled') LIMIT 1").fetchone())


def _inspect_python(accounts, usage, state):
    state.update(accounts=_account_count(accounts),
                 storage="sqlite" if (Path(usage) / wb_ledger.NAME).is_file() else "jsonl")
    try:
        state.update(wb_ledger.measure_upgrade(str(usage)))
    except Exception:
        return "ledger"
    return "ready"


def _inspect(accounts, usage, state):
    reason = _inspect_python(accounts, usage, state)
    if reason != "ready":
        return reason
    return gate._probe(accounts, usage)


def view(accounts, usage):
    if os.getenv("WB_WIZARD_ENABLED") != "1":
        return None
    with _LOCK:
        state = _read(accounts)
        if not state or state["state"] == "closed":
            return None
        if state["state"] == "offer":
            state["reason"] = _inspect(accounts, usage, state)
        return _public(state)


def fail(accounts_dir, reason):
    with _LOCK:
        state = _read(accounts_dir)
        if not state or state["state"] != "running":
            return
        state.update(state="failed", reason=reason, phase="failed")
        _write(accounts_dir, state)


def decide(accounts, usage, action, manager):
    if os.getenv("WB_WIZARD_ENABLED") != "1":
        raise ValueError("wizard disabled")
    with _LOCK:
        state = _read(accounts)
        if not state or state["state"] == "running":
            raise ValueError("wizard unavailable")
        if action == "dismiss" and state["state"] in ("done", "failed"):
            state["state"] = "closed" if state["state"] == "done" else "kept"
            _write(accounts, state)
            return None if state["state"] == "closed" else _public(state)
        if os.getenv("WB_UPGRADE_MODE") != "python" or os.getenv("WB_UPGRADE_LOCKED") != "0":
            raise ValueError("locked")
        if action == "review" and state["state"] in ("kept", "later", "failed", "offer"):
            state.update(state="offer", phase="check", percent=0, processed=0)
            state["reason"] = _inspect(accounts, usage, state)
        elif state["state"] not in ("offer", "later", "failed"):
            raise ValueError("choice already made")
        elif action in ("later", "keep"):
            state["state"] = "later" if action == "later" else "kept"
            if action == "keep" and Path(accounts).is_dir():
                if not (Path(usage) / wb_ledger.NAME).exists():
                    import wb_settings
                    if "usage_db_enabled" not in wb_settings.load(str(accounts)):
                        wb_settings.set_usage_db_enabled(str(accounts), False)
        elif action == "convert_python":
            if backup.status(backup.roots(accounts, usage))["phase"] in ("pending", "applying"):
                raise ValueError("restore pending")
            if (Path(usage) / wb_ledger.NAME).exists():
                raise ValueError("already sqlite")
            reason = _inspect_python(accounts, usage, state)
            if reason != "ready":
                state.update(state="failed", phase="failed", reason=reason)
                _write(accounts, state)
                return _public(state)
            state.update(state="running", phase="check", reason="ready", percent=1,
                         processed=0, target="python", job=secrets.token_hex(12))
            _write(accounts, state)
            try:
                if manager is None or not manager.start_wizard():
                    raise ValueError("busy")
            except Exception:
                fail(accounts, "busy")
                raise
            return _public(state)
        elif action == "start":
            if backup.status(backup.roots(accounts, usage))["phase"] in ("pending", "applying"):
                raise ValueError("restore pending")
            reason = _inspect(accounts, usage, state)
            if reason != "ready":
                state.update(state="failed", phase="failed", reason=reason)
                _write(accounts, state)
                return _public(state)
            state.update(state="running", phase="check", reason="ready", percent=1,
                         processed=0, target="go", job=secrets.token_hex(12))
            _write(accounts, state)
            try:
                if manager is None or not manager.start_wizard():
                    raise ValueError("busy")
            except Exception:
                fail(accounts, "busy")
                raise
            return _public(state)
        else:
            raise ValueError("unknown choice")
        _write(accounts, state)
        return _public(state)


def relaunch(args, accounts, usage):
    # The parent remains alive on Windows. Exiting also terminates all old
    # daemon writers before it reacquires the lock and opens the data files.
    if os.name == "nt":
        raise SystemExit(_HANDOFF)
    cmd = [sys.executable, "-X", "utf8", "-u", str(gate.ROOT / "wb_upgrade.py"),
           "--port", str(args.port), "--accounts-dir", str(accounts), "--usage-dir", str(usage)]
    if args.lan:
        cmd.append("--lan")
    env = os.environ.copy()
    env.pop("WB_GATEWAY_ENGINE", None)
    env["WB_WIZARD_HANDOFF"] = _read(accounts)["job"]
    os.execve(cmd[0], cmd, env)

def _existing_profile(accounts, usage, cfg):
    if not (usage / wb_ledger.NAME).exists() and gate._legacy(usage):
        return True
    if _is_go(accounts, usage, cfg):
        return False
    return bool(cfg or (usage / wb_ledger.NAME).exists() or gate._legacy(usage)
                or _account_count(accounts))


def _offer(accounts, usage, cfg):
    if not any(k in cfg for k in ("api_keys", "api_key_set", "api_key", "launcher_key")):
        # The existing API_KEY environment variable continues to win.
        import wb_settings
        wb_settings.ensure_launcher_key(str(accounts))
    state = dict(state="offer", storage="jsonl", reason="ready", accounts=0,
                 phase="check", backup="", total=0, processed=0, percent=0,
                 requests=0, credit=0, tokens=0)
    return state


def _classic(accounts, usage, state):
    gate._verify(usage, python=True)
    _write(accounts, state)
    return "python", "legacy" if not (usage / wb_ledger.NAME).exists() else "rollback", state["backup"]


def _run(accounts, usage, state, endpoint):
    import wb_upgrade_backup
    import wb_upgrade_progress
    reason = "policy"

    def step(phase, percent):
        state.update(phase=phase, percent=percent)
        _write(accounts, state)

    def rows(n):
        state.update(processed=n, percent=min(83, 20 + 63 * n // max(1, state["total"])))

    target = state.get("target", "go")
    try:
        with wb_upgrade_progress.serving(*endpoint, lambda: state.copy()):
            step("check", 3)
            if target == "python":
                if (usage / wb_ledger.NAME).exists():
                    raise gate.Blocked("ledger")
                reason = _inspect_python(accounts, usage, state)
            else:
                reason = _inspect(accounts, usage, state)
            if reason != "ready":
                raise gate.Blocked(reason)
            state["converted_jsonl"] = state["storage"] == "jsonl"
            reason = "backup"
            step("backup", 10)
            state["backup"] = wb_upgrade_backup.ensure(accounts, usage, fresh=True)
            if not state["backup"]:
                raise gate.Blocked("backup")
            if state["storage"] == "jsonl":
                reason = "conversion"
                step("convert", 20)
                wb_ledger.convert(str(usage), accounts=str(accounts), row_progress=rows, expected=state)
            reason = "ledger"
            state["processed"] = state["total"]
            step("verify", 85)
            gate._verify(usage, python=True)
            actual = wb_ledger.measure_upgrade(str(usage))
            if (any(state[k] != actual[k] for k in ("requests", "total", "tokens"))
                    or not math.isclose(state["credit"], actual["credit"], rel_tol=1e-12, abs_tol=1e-7)):
                raise gate.Blocked("ledger")
            if state["storage"] == "jsonl":
                reason = "conversion"
                wb_ledger.retire_legacy(str(usage), str(accounts))
                if target == "python":
                    import wb_settings
                    wb_settings.set_usage_db_enabled(str(accounts), True)
            if target == "python":
                gate.write_choice(accounts, "python")
                step("start", 93)
                step("health", 97)
                state.update(state="done", phase="done", percent=100, reason="ready", storage="sqlite")
                _write(accounts, state)
                return "python", "rollback", state["backup"]
            reason = "policy"
            step("start", 93)
            result = gate._probe(accounts, usage)
            if result != "ready":
                raise gate.Blocked(result)
            step("health", 97)
        return "go", "ready", state["backup"]
    except Exception as exc:
        if isinstance(exc, gate.Blocked):
            reason = str(exc)
        state.update(state="failed", phase="failed", reason=reason)
        # If the target database itself is suspect, do not serve either
        # engine until the operator resolves the inconsistency.
        _write(accounts, state)
        if reason == "ledger" and (usage / wb_ledger.NAME).exists():
            raise gate.Blocked("ledger") from None
        return _classic(accounts, usage, state)


def plan(accounts, usage, cfg, endpoint):
    """Return a launcher plan, or None to use an explicit/established Go choice."""
    state = _read(accounts)
    choice = gate._control(accounts) / "next-engine"
    if (state and state.get("job") and state["state"] in ("running", "done")
            and os.getenv("WB_WIZARD_RECOVERY") == state["job"]):
        state.update(state="failed", phase="failed", reason="policy")
        return _classic(accounts, usage, state)
    if state and state["state"] == "running":
        if state.get("job") and os.environ.get("WB_WIZARD_HANDOFF") == state["job"]:
            return _run(accounts, usage, state, endpoint)
        # No implicit retry after SIGKILL or a rejected Go startup.
        state.update(state="failed", phase="failed", reason="interrupted")
        return _classic(accounts, usage, state)
    if choice.exists():
        return None
    if not state:
        if not _existing_profile(accounts, usage, cfg):
            return None
        gate._verify(usage, python=True)
        original = gate._archive(accounts, usage)
        state = _offer(accounts, usage, cfg)
        state["backup"] = original
    if state["state"] in ("closed", "done"):
        return None
    if state["state"] == "later":
        state.update(state="offer")
    return _classic(accounts, usage, state)


def environment(accounts, mode, env, explicit):
    for key in ("WB_WIZARD_RECOVERY", "WB_WIZARD_HANDOFF", "WB_WIZARD_PENDING", "WB_WIZARD_ENABLED", "WB_WIZARD_JOB"):
        env.pop(key, None)
    if explicit:
        return
    state = _read(accounts)
    if (gate._control(accounts) / "next-engine").exists() and not (state and state["state"] == "done"):
        return
    if state and state["state"] != "closed":
        env["WB_WIZARD_ENABLED"] = "1"
        if mode == "python" and not (gate._control(accounts) / "next-engine").exists():
            env["WB_WIZARD_PENDING"] = "1"
        elif state["state"] == "running":
            env["WB_WIZARD_JOB"] = state["job"]


def ready(accounts, control):
    """Called only by the authenticated worker attached to the new Go parent."""
    job = os.getenv("WB_WIZARD_JOB")
    if not job:
        return
    with _LOCK:
        state = _read(accounts)
        if not state or state.get("job") != job or state["state"] != "running":
            return
        health = control.status()
        if (not health.get("ok") or not health.get("managed_panel") or health.get("deep_blocked")
                or health.get("blocked") or health.get("unresolved")):
            raise RuntimeError("new Go parent is not ready")
        state.update(state="done", phase="done", percent=100, reason="ready")
        _write(accounts, state)


def _usage_bytes(usage):
    base = Path(usage)
    log = str(base / "usage.jsonl")
    total = int(wb_usage_io.log_key(log)[0] or 0)
    pruned = wb_usage_io.pruned_stamp(log)
    if pruned:
        try:
            total += int(pruned[2])
        except (TypeError, ValueError, IndexError):
            pass
    return total


def _has_existing_profile(accounts, usage, sqlite_exists, has_legacy):
    if has_legacy or _account_count(accounts) > 0:
        return True
    sfile = Path(accounts) / "settings.json"
    if sfile.exists() and not backup._link(sfile.lstat()):
        try:
            cfg = json.loads(sfile.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError):
            return True
        if isinstance(cfg, dict) and any(k not in ("launcher_key", "daily_chat_random") for k in cfg):
            return True
    if sqlite_exists:
        db_path = Path(usage) / wb_ledger.NAME
        if db_path.is_file() and not backup._link(db_path.lstat()):
            try:
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2)) as cx:
                    cx.execute("PRAGMA trusted_schema=OFF")
                    if cx.execute("SELECT 1 FROM events LIMIT 1").fetchone():
                        return True
            except sqlite3.Error:
                return True
    return False


def onboarding_view(accounts, usage, manager=None, detail=False):
    """Return unified single-dialog onboarding and engine status snapshot."""
    accounts_p = Path(accounts)
    usage_p = Path(usage)
    launch_mode = "unified" if os.environ.get("WB_UPGRADE_LAUNCH") == "1" else "direct"
    active_fn = getattr(manager, "active_engine", None)
    running_engine = active_fn() if callable(active_fn) else "unknown"
    if running_engine not in ("python", "go"):
        running_engine = "go" if os.environ.get("WB_UPGRADE_MODE") == "go" else "python"
    if launch_mode == "unified":
        locked = os.environ.get("WB_UPGRADE_LOCKED") == "1"
        lock_reason = "env" if locked else None
    else:
        locked = bool(getattr(manager, "override", ""))
        lock_reason = "override" if locked else None

    wizard = view(accounts, usage)
    try:
        raw_state = _read(accounts) if wizard else None
    except Exception:
        raw_state = None
    confirmed, confirmed_engine = is_confirmed(accounts)
    sqlite_exists = (usage_p / wb_ledger.NAME).is_file()
    has_legacy = (not sqlite_exists) and gate._legacy(usage_p)
    storage = "sqlite" if sqlite_exists else ("jsonl" if has_legacy else "empty")

    if wizard and wizard.get("state") in ("offer", "running", "done", "failed"):
        required = True
    elif confirmed:
        required = False
    else:
        required = _has_existing_profile(accounts_p, usage_p, sqlite_exists, has_legacy)

    bin_fn = getattr(manager, "binary", None)
    go_avail = bool(bin_fn()) if callable(bin_fn) else bool(gate._binary())
    snap = {
        "required": bool(required),
        "confirmed": bool(confirmed),
        "confirmed_engine": confirmed_engine,
        "repo_profile": REPO_PROFILE,
        "recommended_engine": recommended_engine(),
        "launch_mode": launch_mode,
        "running_engine": running_engine,
        "target_engine": (raw_state or {}).get("target") or running_engine,
        "locked": locked,
        "lock_reason": lock_reason,
        "go_available": go_avail,
        "go_reason": "ready",
        "storage": storage,
        "converted": sqlite_exists,
        "wizard_converted": bool((raw_state or {}).get("converted_jsonl", False)),
        "accounts": None,
        "requests": None,
        "tokens": None,
        "credit": None,
        "usage_bytes": 0,
        "wizard": wizard,
    }

    if not required and not detail:
        return snap

    snap["accounts"] = _account_count(accounts)
    if wizard and all(k in wizard for k in ("requests", "tokens", "credit")):
        snap["requests"] = wizard["requests"]
        snap["tokens"] = wizard["tokens"]
        snap["credit"] = wizard["credit"]
    else:
        try:
            measured = wb_ledger.measure_upgrade(str(usage))
            snap["requests"] = measured["requests"]
            snap["tokens"] = measured["tokens"]
            snap["credit"] = measured["credit"]
        except Exception:
            snap["requests"] = 0
            snap["tokens"] = 0
            snap["credit"] = 0

    if storage == "jsonl":
        snap["usage_bytes"] = _usage_bytes(usage_p)

    if wizard:
        snap["go_reason"] = wizard.get("reason") or "ready"
        snap["go_available"] = snap["go_reason"] != "missing_go"
    elif running_engine == "go":
        snap["go_available"] = True
        snap["go_reason"] = "ready"
    else:
        if not snap["go_available"]:
            snap["go_reason"] = "missing_go"
        elif launch_mode == "unified":
            snap["go_reason"] = gate._probe(accounts_p, usage_p)
            snap["go_available"] = snap["go_reason"] != "missing_go"
        else:
            snap["go_reason"] = "ready"
    return snap

"""M20.8 offline gate and launcher. The saved engine never selects a backup."""
import wb_layout
import argparse
import errno
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile

import wb_data_backup as backup
import wb_gateway_supervisor
import wb_ledger
import wb_settings
import wb_usage_io

ROOT = Path(__file__).resolve().parent
REASONS = {
    "ready": "Go configuration accepted",
    "empty": "new installation",
    "default_python": "Python selected by default for new installation",
    "forced": "engine selected by environment",
    "rollback": "Python selected, keeping the current ledger",
    "legacy": "Open the Python panel, enable SQLite conversion, then restart",
    "missing_go": "Go executable unavailable, using Python",
    "settings": "Check settings.json and access restrictions",
    "auth": "Check configured API keys and authentication settings",
    "accounts": "Check account files and proxy slots",
    "providers": "Check provider configuration and account files",
    "media": "Check media settings and price catalog",
    "policy": "Go policy check failed, repair settings before restarting",
    "restore": "Check pending backup and restore state",
    "ledger": "Invalid ledger or unfinished settlements, check storage before retrying",
    "backup": "Cannot verify safety archive, check disk space and permissions",
    "busy": "Data directory or public port in use, stop the previous instance first",
    "conversion": "Conversion failed, check the journal and free disk space",
}


class Blocked(ValueError):
    """A boot failure with a public, non-sensitive reason."""


def _control(accounts):
    return Path(accounts) / backup.CONTROL


def _choice(accounts):
    path = _control(accounts) / "next-engine"
    if not path.exists():
        return "go"
    if backup._link(path.lstat()) or backup._link(path.parent.lstat()):
        raise Blocked("settings")
    engine = path.read_bytes()
    if engine not in (b"go", b"python"):
        raise Blocked("settings")
    return engine.decode()


def status(accounts, usage):
    env = os.environ
    if env.get("WB_UPGRADE_LAUNCH") != "1":
        return None
    if env.get("WB_WIZARD_PENDING") == "1":
        return None  # All Python-to-Go transitions now require the wizard.
    mode = env["WB_UPGRADE_MODE"]
    locked = env.get("WB_UPGRADE_LOCKED") == "1"
    return dict(enabled=True, mode=mode, next=mode if locked else _choice(accounts),
                reason=env["WB_UPGRADE_REASON"], locked=locked,
                backup=Path(env.get("WB_UPGRADE_BACKUP", "")).name)


def write_choice(accounts, engine):
    if engine not in ("go", "python"):
        raise ValueError("engine selection unavailable")
    target = backup._private_dir(_control(accounts)) / "next-engine"
    fd, name = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(engine.encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def _is_strict_settlement(accounts):
    env = os.environ.get("WB_GATEWAY_STRICT_SETTLEMENT", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return _settings(Path(accounts)).get("strict_settlement") is True


def select(accounts, usage, engine):
    info = status(accounts, usage)
    if not info or info["locked"] or engine not in ("go", "python"):
        raise ValueError("engine selection unavailable")
    if engine == "python":
        # A stale intent must not be silently bypassed by the classic engine.
        # Active requests will drain before the launcher validates again.
        try:
            strict = _is_strict_settlement(accounts)
        except Blocked:
            raise ValueError("settings unavailable") from None
        if strict:
            db = Path(usage).resolve() / wb_ledger.NAME
            if db.is_file():
                try:
                    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=2)) as cx:
                        if cx.execute("SELECT 1 FROM extra WHERE name='hybrid_unresolved' LIMIT 1").fetchone():
                            raise ValueError("unresolved settlement")
                except sqlite3.Error:
                    raise ValueError("ledger unavailable") from None
    if engine == "go":
        if not (Path(usage) / wb_ledger.NAME).is_file() or _probe(accounts, usage) != "ready":
            raise ValueError("incompatible configuration")
    write_choice(accounts, engine)
    if Path(accounts).is_dir():
        import wb_wizard
        storage = "sqlite" if (Path(usage) / wb_ledger.NAME).is_file() else "jsonl"
        wb_wizard.write_confirmed(accounts, engine, storage)


def _binary():
    path = wb_gateway_supervisor.locate_gateway_binary(str(ROOT))
    return os.path.abspath(path) if path and os.access(path, os.X_OK) else ""


def _creation_flags():
    # A console-subsystem Go executable would open a new window under pythonw.
    if os.name == "nt" and Path(sys.executable).stem.lower() == "pythonw":
        return subprocess.CREATE_NO_WINDOW
    return 0


def _probe(accounts, usage):
    binary = _binary()
    if not binary:
        return "missing_go"
    try:
        proc = subprocess.run([binary, "--autonomous", "--check-config", "--accounts-dir",
                               str(accounts), "--usage-dir", str(usage)], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, creationflags=_creation_flags())
        data = json.loads(proc.stdout)
        if proc.returncode == 0 and data.get("ok") is True:
            return "ready"
        reason = data.get("reason")
        if reason in ("auth", "settings", "accounts", "media", "providers", "restore"):
            return reason
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.EACCES, errno.ENOEXEC) or getattr(exc, "winerror", 0) == 193:
            return "missing_go"
    except (subprocess.TimeoutExpired, ValueError, AttributeError):
        pass
    return "policy"


def _settings(accounts):
    f = accounts / "settings.json"
    if not f.exists():
        return {}
    try:
        if backup._link(f.lstat()):
            raise Blocked("settings")
        def unique(pairs):
            data = dict(pairs)
            if len(data) != len(pairs):
                raise Blocked("settings")
            return data
        cfg = json.loads(f.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
        if not isinstance(cfg, dict) or type(cfg.get("usage_db_enabled", False)) is not bool:
            raise Blocked("settings")
        return cfg
    except (ValueError, OSError, RecursionError):
        raise Blocked("settings") from None


def _verify(usage, python=False, inspect_only=False, strict_settlement=False):
    path = usage / wb_ledger.NAME
    for name in (path, *(usage / (wb_ledger.NAME + suffix) for suffix in ("-wal", "-journal", "-shm"))):
        if backup._exists(name) and (backup._link(name.lstat()) or not name.is_file()):
            raise Blocked("ledger")
    if not path.exists():
        if any((usage / (wb_ledger.NAME + ext)).exists() for ext in ("-shm", "-wal", "-journal")):
            raise Blocked("ledger")
        return False
    try:
        if inspect_only:
            # mode=ro alone can still create WAL sidecars in the source directory.
            with tempfile.TemporaryDirectory() as work:
                for source in (path, usage / (wb_ledger.NAME + "-wal"), usage / (wb_ledger.NAME + "-journal")):
                    if source.exists():
                        shutil.copyfile(source, Path(work) / source.name)
                return _verify(Path(work), python, strict_settlement=strict_settlement)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            wb_ledger._verify(db)
            if python and strict_settlement and db.execute("SELECT 1 FROM extra WHERE name IN "
                                     "('hybrid_unresolved','hybrid_intent') LIMIT 1").fetchone():
                raise Blocked("ledger")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise Blocked("ledger") from None
    return True


def _legacy(usage):
    log = str(usage / "usage.jsonl")
    return bool(wb_usage_io.log_key(log)[0] or wb_usage_io.pruned_stamp(log))


def _archive(accounts, usage):
    import wb_upgrade_backup
    try:
        return wb_upgrade_backup.ensure(accounts, usage) or ""
    except Exception:
        raise Blocked("backup") from None


def prepare(accounts, usage, forced="", convert=False, *, endpoint=None):
    """Only run offline. Do not reopen a failed Go transaction in Python."""
    if forced not in ("", "go", "python"):
        raise Blocked("settings")
    roots = backup.roots(accounts, usage)
    backup._check_roots(roots)
    state = backup.status(roots)
    if state["phase"] in ("pending", "applying"):
        if state["phase"] == "pending":
            _archive(accounts, usage)
        if backup.apply_pending(roots) != "restored":
            raise Blocked("restore")
        (_control(accounts) / "wizard-v1.json").unlink(missing_ok=True)
        (_control(accounts) / "engine-choice-v1.json").unlink(missing_ok=True)
    cfg = _settings(accounts)
    if endpoint is not None and not forced and not convert and state["phase"] not in ("pending", "applying"):
        import wb_wizard
        wizard = wb_wizard.plan(accounts, usage, cfg, endpoint)
        if wizard:
            return wizard
    import wb_wizard
    fresh_install = (
        not forced
        and not convert
        and state["phase"] not in ("pending", "applying")
        and not (_control(accounts) / "next-engine").exists()
        and wb_wizard._read(accounts) is None
        and not wb_wizard._existing_profile(accounts, usage, cfg)
        and not wb_wizard._is_go(accounts, usage, cfg)
    )
    preference = wb_wizard.recommended_engine() if fresh_install else (forced or _choice(accounts))
    native = _verify(usage, preference == "python", strict_settlement=_is_strict_settlement(accounts))
    archive = _archive(accounts, usage)
    legacy = not native and (_legacy(usage) or cfg.get("usage_db_enabled") is False)
    if legacy and not convert and cfg.get("usage_db_enabled") is not True:
        if cfg.get("auth_disabled") is True and preference != "python":
            raise Blocked("auth")
        return "python", "legacy", archive
    if preference == "go":
        if not (accounts / "settings.json").exists() or (
                not os.environ.get("API_KEY") and not any(k in cfg for k in
                ("api_keys", "launcher_key", "api_key", "api_key_set"))):
            wb_settings.ensure_launcher_key(str(accounts))
        result = _probe(accounts, usage)
        if result == "missing_go" and not forced and cfg.get("auth_disabled") is not True:
            _verify(usage, python=True, strict_settlement=_is_strict_settlement(accounts))
        elif result != "ready":
            raise Blocked(result)
    if not native:
        try:
            wb_ledger.convert(str(usage), accounts=str(accounts), progress=lambda msg: print(msg, flush=True))
            if not _verify(usage):
                raise Blocked("ledger")
            wb_ledger.retire_legacy(str(usage), str(accounts))
        except Exception:
            raise Blocked("conversion") from None
    if fresh_install and (preference == "python" or result == "ready"):
        write_choice(accounts, preference)
        wb_wizard.write_confirmed(accounts, preference, "sqlite")
        return (preference, "default_python" if preference == "python" else "ready", archive)
    if preference == "python":
        return "python", "forced" if forced else "rollback", archive
    if result == "ready":
        if convert:
            # --convert bypasses plan(). Retire a pending wizard only after
            # verified conversion and Go preflight, under the launcher locks.
            import wb_wizard
            pending = wb_wizard._read(accounts)
            if pending and pending["state"] not in ("closed", "done"):
                pending.update(state="closed", storage="sqlite", phase="done",
                               percent=100, reason="ready", backup=archive)
                pending.pop("job", None)
                wb_wizard._write(accounts, pending)
        return "go", "forced" if forced else "ready", archive
    return "python", result, archive


@contextmanager
def _exclusive(path):
    if path.is_symlink():
        raise Blocked("busy")
    try:
        handle = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        raise Blocked("busy") from None
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Blocked("busy") from None
        yield
    finally:
        os.close(handle)


def check(accounts, usage):
    """Inspect existing data without generating keys, conversion or backup."""
    backup._check_roots(backup.roots(accounts, usage))
    if backup.status(backup.roots(accounts, usage))["phase"] in ("pending", "applying"):
        return "restore"
    cfg = _settings(accounts)
    if not _verify(usage, inspect_only=True):
        if _legacy(usage) or cfg.get("usage_db_enabled") is False:
            return "legacy"
    if not (accounts / "settings.json").exists():
        return "empty" if _binary() else "missing_go"
    return _probe(accounts, usage)


def launch(args):
    accounts = Path(args.accounts_dir).absolute()
    usage = Path(args.usage_dir).absolute()
    for path in (accounts, usage):
        if path.is_symlink() or path.exists() and backup._link(path.lstat()):
            raise Blocked("settings")
    if not os.environ.get("API_KEY") and os.environ.get("WB_PROXY_KEY"):
        os.environ["API_KEY"] = os.environ["WB_PROXY_KEY"]
    if args.check:
        result = check(accounts, usage)
        print(json.dumps(dict(ok=result in ("ready", "empty"), reason=result)))
        return 0 if result in ("ready", "empty") else 1
    host = "0.0.0.0" if args.lan else "127.0.0.1"
    forced = os.environ.get("WB_GATEWAY_ENGINE", "").strip().lower()
    if not 1 <= args.port <= 65535:
        raise Blocked("settings")
    accounts.mkdir(parents=True, exist_ok=True, mode=0o700)
    usage.mkdir(parents=True, exist_ok=True, mode=0o700)
    with socket.socket() as sock:
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, args.port))
        except OSError:
            raise Blocked("busy") from None
        sock.close()  # migration progress temporarily uses the same port
        with _exclusive(backup._private_dir(_control(accounts)) / "upgrade.lock"), \
                _exclusive(usage / ".wb-gateway.lock"):
            mode, reason, archive = prepare(accounts, usage, forced, args.convert, endpoint=(host, args.port))
    print("v2.8.5", mode, REASONS[reason], flush=True)
    if archive:
        print("Verified backup", Path(archive).name, flush=True)
    env = os.environ.copy()
    for k in ("WB_GATEWAY_DEEP", "WB_RESIDENT_WORKER", "WB_GO_PARENT"):
        env.pop(k, None)
    env.update(ACCOUNTS_DIR=str(accounts), WB_PROXY_USAGE_DIR=str(usage),
               WB_UPGRADE_FORCED=forced, WB_UPGRADE_LAUNCH="1", WB_UPGRADE_MODE=mode, WB_UPGRADE_REASON=reason,
               WB_UPGRADE_BACKUP=Path(archive).name if archive else "",
               WB_UPGRADE_LOCKED="1" if forced else "0", WB_GATEWAY_ENGINE=mode)
    import wb_wizard
    wb_wizard.environment(accounts, mode, env, forced or args.convert)
    if wb_layout.SOURCE:
        for key, folder in (("WB_PROXY_CATALOG_DIR", "catalog"), ("WB_MEDIA_DIR", "media"),
                            ("WB_SUBBRIDGE_DATA_DIR", "subbridge-data")):
            env.setdefault(key, str(wb_layout.DATA / folder))
    dirs = ["--accounts-dir", str(accounts), "--usage-dir", str(usage)]
    if mode == "python":
        # Loopback rollback must retain the same launch key as LAN mode.
        cfg = _settings(accounts)
        if not env.get("API_KEY") and cfg.get("launcher_key") and not (
                "api_keys" in cfg or "api_key_set" in cfg):
            env["API_KEY"] = str(cfg["launcher_key"])
        cmd = [sys.executable, "-X", "utf8", "-u", str(ROOT / "wb_proxy.py"),
               "--gateway-engine", "python", "--host", host, "--port", str(args.port)]
    else:
        # Legacy portable updaters only acknowledge a matching /health Server
        # header. Derive this from the installed application, never the target tag.
        from wb_update_portable import _served_version
        env["WB_UPGRADE_VERSION"] = _served_version(ROOT / "wb_proxy.py")
        cmd = [_binary(), "--autonomous", "--panel", "--app-dir", str(ROOT),
               "--python", sys.executable, "--listen", f"{host}:{args.port}"]
    cmd.extend(dirs)
    if args.lan:
        cmd.append("--lan")
    try:
        if os.name != "nt":
            os.execve(cmd[0], cmd, env)
        code = subprocess.call(cmd, env=env, creationflags=_creation_flags())
    except OSError:
        # A removed executable after preflight has never accepted traffic.
        if mode != "go" or not env.get("WB_WIZARD_JOB"):
            raise
        os.environ["WB_WIZARD_RECOVERY"] = env["WB_WIZARD_JOB"]
        try:
            return launch(args)
        finally:
            os.environ.pop("WB_WIZARD_RECOVERY", None)
    if os.name == "nt":
        if code == wb_wizard._HANDOFF and mode == "python" and env.get("WB_WIZARD_PENDING"):
            job = wb_wizard._read(accounts)
            if job and job["state"] == "running":
                os.environ["WB_WIZARD_HANDOFF"] = job["job"]
                try:
                    return launch(args)
                finally:
                    os.environ.pop("WB_WIZARD_HANDOFF", None)
        return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=os.getenv("PORT", "8788"))
    parser.add_argument("--lan", action="store_true")
    parser.add_argument("--accounts-dir", default=os.getenv("ACCOUNTS_DIR") or str(wb_layout.DATA / "accounts"))
    parser.add_argument("--usage-dir", default=os.getenv("WB_PROXY_USAGE_DIR") or str(wb_layout.DATA / "usage"))
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--check", action="store_true", help="inspect only, with no conversion")
    choice.add_argument("--convert", action="store_true", help="approve conversion of legacy data")
    args = parser.parse_args()
    try:
        return launch(args)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Blocked) else "restore" if isinstance(exc, backup.BackupError) else "settings"
        if args.check:
            print(json.dumps(dict(ok=False, reason=reason)))
        print("v2.8.5 stopped", reason, REASONS.get(reason, "preflight failed"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.modules.setdefault("wb_upgrade", sys.modules[__name__])
    sys.exit(main())

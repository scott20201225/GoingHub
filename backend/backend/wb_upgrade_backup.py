"""Pre-start safety archive. Call after restore and before opening any writers."""
import wb_layout
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import threading

import wb_data_backup as backup
import wb_ledger
import wb_usage_io

_LOCK = threading.Lock()
_LOG = "usage/usage.jsonl"
_LEDGER = "usage/" + wb_ledger.NAME
_DATABASES = (_LEDGER, "usage/logs.sqlite3")


def _digest(source):
    h = hashlib.sha256()
    for block in iter(lambda: source.read(backup.CHUNK), b""):
        h.update(block)
    return h.hexdigest()


def _safe(path, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if backup._link(info) or not expected(info.st_mode):
        raise backup.BackupError("Unsafe upgrade backup path.")
    return info


def _files(root, group, parts=()):
    # Independently enumerate: write_zip tolerates a disappearing file during
    # a live export, whereas an upgrade must fail if any input is missing.
    for path in root.joinpath(*parts).iterdir():
        relative = (*parts, path.name)
        if backup._skip(group, relative):
            continue
        info = path.lstat()
        if backup._link(info):
            raise backup.BackupError("Linked files cannot be backed up safely.")
        if stat.S_ISDIR(info.st_mode):
            yield from _files(root, group, relative)
        elif stat.S_ISREG(info.st_mode):
            yield group + "/" + "/".join(relative), path
        else:
            raise backup.BackupError("Unsupported file in upgrade data.")


def _inventory(data):
    files = {}
    for group, root in data.items():
        if backup._exists(root):
            _safe(root, True)
            files.update(_files(root, group))
    usage = data["usage"]
    for name in (wb_ledger.NAME, "logs.sqlite3"):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = usage / (name + suffix)
            if backup._exists(sidecar):
                _safe(sidecar)
                if "usage/" + name not in files:
                    raise backup.BackupError("Missing SQLite database.")
    if _LEDGER in files:
        # These were migrated into the primary ledger. The v2 importer
        # explicitly rejects mixed legacy and native entries.
        for name in (*wb_ledger.AUX, "usage.jsonl", "usage.jsonl.pruned.gz"):
            files.pop("usage/" + name, None)
    else:
        segments = usage / "usage.jsonl.segments"
        if backup._exists(segments):
            _safe(segments, True)
            for part in segments.iterdir():
                if wb_usage_io._ARCHIVE.fullmatch(part.name):
                    _safe(part)
                    files[_LOG] = usage / "usage.jsonl"
    return files


def _write(data, files, output, directory):
    if not any(name in files for name in _DATABASES):
        backup.write_zip(data, output)
        return
    # Even SQLite mode=ro may create -wal and -shm beside a closed WAL
    # database. Work on a private offline copy, including the committed WAL
    # (never its transient shared-memory index). The normal exporter then
    # takes SQLite online backups of the copies and uses the standard format.
    with tempfile.TemporaryDirectory(dir=directory) as work:
        # Both roots must be siblings; the normal exporter rejects nested
        # roots even when the inner one lives under the excluded control dir.
        usage = Path(work) / "usage"
        accounts = Path(work) / "accounts"
        sources = {}
        for name, path in files.items():
            if name.startswith("subbridge-data/"):
                continue
            backup._parts(name)
            dest = Path(work) / name
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if name == _LOG:
                with wb_usage_io.open_log(str(path)) as src, dest.open("xb") as out:
                    shutil.copyfileobj(src, out, backup.CHUNK)
                continue
            sources[path] = dest
            if name in _DATABASES:
                for suffix in ("-wal", "-journal"):
                    sources[path.with_name(path.name + suffix)] = dest.with_name(dest.name + suffix)

        def stamps():
            result = {}
            for path in sources:
                if backup._exists(path):
                    st = _safe(path)
                    result[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            return result

        before = stamps()
        for path in before:
            shutil.copyfile(path, sources[path])
        if stamps() != before:
            raise backup.BackupError("Usage storage changed during snapshot.")
        backup.write_zip(dict(data, accounts=accounts, usage=usage), output)


def _verify(path, data, files):
    if not 0 < path.stat().st_size <= backup.MAX_BYTES:
        raise backup.BackupError("Upgrade archive exceeds restore limits.")
    with backup._open_archive(path) as archive:
        groups, members, _ = backup._inspect(archive)
        expected = list(backup.GROUPS if data["subbridge-data"].is_dir() else backup.GROUPS[:2])
        if groups != expected or {item.filename for item, _ in members} != files.keys():
            raise backup.BackupError("Upgrade archive inventory mismatch.")
        for item, _ in members:
            name = item.filename
            with archive.open(item) as member:
                if name in _DATABASES:
                    # Validate the actual archive member, not a live database.
                    with tempfile.TemporaryDirectory(dir=path.parent) as work:
                        db = Path(work) / "snapshot.sqlite3"
                        with open(db, "xb", opener=backup._private_file) as dest:
                            shutil.copyfileobj(member, dest, backup.CHUNK)
                        if name == _LEDGER:
                            wb_ledger.validate(db)
                        else:
                            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as cx:
                                cx.execute("PRAGMA trusted_schema=OFF")
                                if cx.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                                    raise backup.BackupError("Invalid SQLite log snapshot.")
                else:
                    source = (wb_usage_io.open_log(str(files[name])) if name == _LOG
                              else files[name].open("rb"))
                    with source:
                        if _digest(member) != _digest(source):
                            raise backup.BackupError("Upgrade archive content mismatch.")
        if _LEDGER in files and "accounts/settings.json" in files:
            if not isinstance(json.loads(archive.read("accounts/settings.json").decode("utf-8-sig")), dict):
                raise backup.BackupError("Invalid settings for SQLite restore.")


@contextmanager
def _exclusive(directory):
    # Keep the lock inode stable across launches; OS locks expire on crash.
    path = directory / "create.lock"
    if backup._exists(path):
        _safe(path)
    with open(path, "a+b", opener=backup._private_file) as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _generation(data):
    state = backup.status(data)
    if state["phase"] == "applying":
        raise backup.BackupError("Restore is in progress.")
    return str(state["id"]) if state["phase"] == "restored" else None


def _existing(directory, generation):
    # The digest and restore ID are part of the atomic publication. No
    # separate marker can claim success before a complete ZIP exists.
    pattern = re.compile(r"upgrade-(initial|[0-9a-f]{24})-([0-9a-f]{64})\.zip")
    candidates = []
    for path in directory.iterdir():
        match = pattern.fullmatch(path.name)
        if match and (generation is None or match[1] == generation):
            candidates.append((_safe(path).st_mtime_ns, path, match[2]))
    if not candidates:
        return ""
    _, path, expected = max(candidates)
    with path.open("rb") as source:
        if _digest(source) != expected:
            raise backup.BackupError("Damaged upgrade archive.")
    return path.name


def ensure(accounts, usage, *, fresh=False, bridge=None):
    """Return a verified ZIP basename, or an empty string for an empty install."""
    data = backup.roots(accounts, usage)
    bridge = bridge or os.environ.get("WB_SUBBRIDGE_DATA_DIR") or wb_layout.DATA / "subbridge-data"
    data["subbridge-data"] = Path(bridge).resolve()
    backup._check_roots(data)
    for root in (Path(accounts), Path(usage), Path(bridge)):
        if backup._exists(root):
            _safe(root, True)
    control = data["accounts"] / backup.CONTROL
    directory = control / "upgrade"
    with _LOCK:
        if backup._exists(control):
            _safe(control, True)
        if backup._exists(control / "state.json"):
            _safe(control / "state.json")
        generation = _generation(data)
        if not backup._exists(directory) and not _inventory(data):
            return ""
        if backup._exists(directory):
            _safe(directory, True)
        backup._private_dir(control)
        backup._private_dir(directory)
        with _exclusive(directory):
            existing = _existing(directory, generation)
            if existing and not fresh:
                return existing
            files = _inventory(data)
            if not files:
                return ""
            fd, temp = tempfile.mkstemp(prefix=".creating-", suffix=".tmp", dir=directory)
            temp = Path(temp)
            try:
                with os.fdopen(fd, "w+b") as output:
                    _write(data, files, output, directory)
                    output.flush()
                    os.fsync(output.fileno())
                _verify(temp, data, files)
                if _inventory(data) != files or generation != _generation(data):
                    raise backup.BackupError("Data changed during upgrade backup.")
                with temp.open("rb") as source:
                    name = "upgrade-%s-%s.zip" % (generation or "initial", _digest(source))
                os.replace(temp, directory / name)
                wb_usage_io._sync_directory(directory)
                return name
            finally:
                temp.unlink(missing_ok=True)

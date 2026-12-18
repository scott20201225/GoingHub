# -*- coding: utf-8 -*-
"""Portable-package updater (issue #560).

The panel's install button used to require the root-owned systemd worker.
A portable zip has no unit files, so this module implements the same
contract for it: download the release zip, verify SHA256SUMS, stop the
gateway, replace the files listed in release-manifest.json, restart, and
roll back on failure. The work runs in a detached helper (wb_update_apply.py)
because a process cannot replace and restart itself.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

REPO_DEFAULT = "niyouqianma/workbuddy2api-hub"
UPDATES_DIR = "updates"
STATUS_NAME = "status.json"
MANIFEST_NAME = "release-manifest.json"
HELPER_NAME = "wb_update_apply.py"
BACKUP_PREFIX = "backup-"
#: Transient copy of the live app layer taken while a rollback is in flight.
#: It is not a retained backup (it is removed once the rollback succeeds); it
#: exists so a rollback that ends in a gateway that will not start can be undone
#: without re-downloading anything.
SAFETY_DIR = ".rollback-safety"
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
ACTIVE_STATES = frozenset((
    "queued", "downloading", "verifying", "backing_up", "stopping",
    "applying", "restoring", "restarting", "checking", "rolling_back",
))
_UNSET = object()
VISIBLE_STATES = ACTIVE_STATES | frozenset((
    "idle", "succeeded", "restored", "rolled_back", "failed", "unavailable",
))
DOWNLOAD_RETRIES = 3
DOWNLOAD_RETRY_DELAY = 0.5


class UpdateError(Exception):
    """A user-visible reason the portable update was refused."""


def app_root():
    """The folder holding wb_proxy.py (the package's `wb-proxy/`)."""
    return os.path.dirname(os.path.abspath(__file__))


def package_root():
    """The extraction root: release-manifest.json may sit one level up."""
    root = app_root()
    if os.path.isfile(os.path.join(root, MANIFEST_NAME)):
        return root
    parent = os.path.dirname(root)
    if os.path.isfile(os.path.join(parent, MANIFEST_NAME)):
        return parent
    return root


def manifest_path():
    return os.path.join(package_root(), MANIFEST_NAME)


def status_path():
    return os.path.join(app_root(), UPDATES_DIR, STATUS_NAME)


def available():
    """True when this process runs from an extracted portable package."""
    if not os.path.isfile(manifest_path()):
        return False
    if not os.path.isfile(os.path.join(app_root(), HELPER_NAME)):
        return False
    if os.name == "nt":
        return os.path.isfile(os.path.join(app_root(), "python", "python.exe"))
    return True


def _write_status(state, version="", message="", path=None):
    if state not in VISIBLE_STATES:
        raise ValueError("invalid update state: %s" % state)
    path = path or status_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "state": state,
        "version": str(version or "")[:32],
        "message": str(message or "")[:240],
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return payload


def status():
    try:
        with open(status_path(), encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {"state": "idle", "version": "", "message": ""}
    if not isinstance(payload, dict) or payload.get("state") not in VISIBLE_STATES:
        return {"state": "idle", "version": "", "message": ""}
    return {
        "state": payload["state"],
        "version": str(payload.get("version") or "")[:32],
        "message": str(payload.get("message") or "")[:240],
    }


def asset_urls(repo, tag, version):
    """(zip_url, sha_url, zip_name) for one stable release."""
    name = "workbuddy2api-hub-v%s.zip" % version
    base = "https://github.com/%s/releases/download/%s" % (repo, tag)
    return base + "/" + name, base + "/SHA256SUMS", name


def parse_checksums(text):
    out = {}
    for line in str(text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out[parts[-1].lstrip("*")] = parts[0].lower()
    return out


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _settings_dir(root):
    env_dir = str(os.getenv("ACCOUNTS_DIR") or "").strip()
    if env_dir:
        return env_dir
    return os.path.join(root, "accounts")


def update_proxy_setting(root):
    """Resolve an explicit proxy slot URL from settings.json, or ""."""
    try:
        import wb_settings
        accounts_dir = _settings_dir(root)
        route = wb_settings.update_check_proxy_slot(accounts_dir)
        if not route or route == wb_settings.UPDATE_CHECK_PROXY_SYSTEM:
            return ""
        slot = wb_settings.find_proxy_slot(accounts_dir, route)
        if slot and slot.get("enabled", True):
            return str(slot.get("url") or "").strip()
    except Exception:
        pass
    return ""


def _open_download(req, timeout, proxy=""):
    proxy = str(proxy or "").strip()
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if proxy and url.lower().startswith(("http://", "https://")):
        import wb_socks5
        return wb_socks5.build_opener(proxy).open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _retryable_download_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return isinstance(exc, (urllib.error.URLError, OSError, UpdateError))


def download(url, dest, timeout=60, proxy="", retries=1, retry_delay=None):
    req = urllib.request.Request(url, headers={"User-Agent": "wb-proxy-updater"})
    is_http = str(url or "").lower().startswith(("http://", "https://"))
    attempts = max(1, int(1 if retries is None else retries)) if is_http else 1
    delay = float(DOWNLOAD_RETRY_DELAY if retry_delay is None else retry_delay)
    last_exc = None
    for attempt in range(1, attempts + 1):
        part = None
        try:
            with _open_download(req, timeout=timeout, proxy=proxy) as src:
                with tempfile.NamedTemporaryFile(
                        mode="wb", dir=os.path.dirname(os.path.abspath(dest)),
                        prefix=os.path.basename(dest) + ".", suffix=".part",
                        delete=False) as out:
                    part = out.name
                    shutil.copyfileobj(src, out)
                    length = src.headers.get("Content-Length")
                    if not out.tell() or (length and length.isdecimal() and out.tell() != int(length)):
                        raise UpdateError("Incomplete update download")
            os.replace(part, dest)
            part = None
            return dest
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts or not _retryable_download_error(exc):
                raise
            if delay > 0:
                time.sleep(delay * attempt)
        finally:
            if part is not None:
                try:
                    os.remove(part)
                except FileNotFoundError:
                    pass
    raise last_exc


def _safe_parts(name):
    if not isinstance(name, str) or any(
            part in ("", ".", "..") or part != part.strip() or part.endswith(".")
            or any(ord(c) < 32 or c in '\\:<>|?*"' for c in part)
            for part in name.split("/")):
        raise UpdateError("更新包包含非法路径")
    return name.split("/")


def _managed(files, root=None):
    protected = {"accounts", "usage", "subbridge-data", "updates", ".wb-data-backup",
                 "python", "backup.json", MANIFEST_NAME}
    seen = set()
    for name in files:
        parts = _safe_parts(name)
        if parts[0].casefold() in protected or name.casefold() in seen:
            raise UpdateError("更新包包含受保护或重复文件")
        seen.add(name.casefold())
        if root is not None:
            current = Path(root)
            for part in parts:
                current /= part
                try:
                    info = current.lstat()
                except FileNotFoundError:
                    break
                if current.is_symlink() or getattr(info, "st_file_attributes", 0) & 1024:
                    raise UpdateError("更新路径包含链接")


def backup_upgrade_data(root):
    """Take the last offline snapshot before replacing any program file."""
    import wb_upgrade_backup
    base = Path(root)
    def directory(key, name):
        return Path(os.getenv(key) or base / name).absolute()
    try:
        return wb_upgrade_backup.ensure(
            directory("ACCOUNTS_DIR", "accounts"), directory("WB_PROXY_USAGE_DIR", "usage"),
            bridge=directory("WB_SUBBRIDGE_DATA_DIR", "subbridge-data"), fresh=True)
    except Exception as exc:
        raise UpdateError("账号和用量数据备份未通过校验，已取消安装") from exc


def safe_extract(zip_path, dest, root_name):
    """Extract only the manifest and `<root_name>/...`; reject traversal."""
    if len(_safe_parts(root_name)) != 1:
        raise UpdateError("更新包根目录无效")
    os.makedirs(dest, exist_ok=True)
    seen = set()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            _safe_parts(name)
            if name.casefold() in seen:
                raise UpdateError("更新包含重复路径")
            seen.add(name.casefold())
            norm = name
            if norm != MANIFEST_NAME and not norm.startswith(root_name + "/"):
                continue
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdateError("更新包包含符号链接: %s" % name)
            target = os.path.join(dest, *norm.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            # Keep the entry's unix mode: the launch scripts ship 755 and the
            # post-update restart Popen()s them — a 644 copy dies with EACCES
            # and rolls the whole update back. Entries without unix attrs keep
            # the default mode; setuid/sticky bits are never restored.
            mode = (info.external_attr >> 16) & 0o777
            if mode:
                os.chmod(target, mode)
    return dest


def read_zip_manifest(zip_path):
    """The release-manifest.json inside the zip, before extracting anything."""
    with zipfile.ZipFile(zip_path) as zf:
        try:
            raw = zf.read(MANIFEST_NAME)
        except KeyError:
            raise UpdateError("更新包缺少 release-manifest.json")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise UpdateError("更新包里的 release-manifest.json 无法解析")
    if not isinstance(manifest, dict):
        raise UpdateError("更新包里的 release-manifest.json 不是对象")
    return manifest


def load_manifest(path):
    with open(path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    if not isinstance(manifest, dict):
        raise UpdateError("release-manifest.json 不是对象")
    files = manifest.get("files")
    root = manifest.get("root")
    if not isinstance(files, list) or not all(isinstance(x, str) for x in files):
        raise UpdateError("release-manifest.json 缺少 files")
    if not isinstance(root, str) or not root or "/" in root or "\\" in root:
        raise UpdateError("release-manifest.json 的 root 非法")
    return manifest


def validate_stage(stage, version, root_name):
    manifest = load_manifest(os.path.join(stage, MANIFEST_NAME))
    if str(manifest.get("version") or "") != version:
        raise UpdateError("更新包版本不是 %s" % version)
    if manifest.get("root") != root_name:
        raise UpdateError("更新包 root 不匹配")
    _managed(manifest["files"])
    for rel in manifest["files"]:
        if not os.path.isfile(os.path.join(stage, root_name, *rel.split("/"))):
            raise UpdateError("更新包缺少 %s" % rel)
    proxy = os.path.join(stage, root_name, "wb_proxy.py")
    with open(proxy, encoding="utf-8") as fh:
        text = fh.read()
    match = re.search(r'server_version\s*=\s*"wb-proxy/([^"]+)"', text)
    if not match or match.group(1) != version:
        raise UpdateError("更新包里的 wb_proxy.py 版本不一致")
    if not os.path.isfile(os.path.join(stage, root_name, HELPER_NAME)):
        raise UpdateError("更新包缺少 %s" % HELPER_NAME)
    return manifest


def profile_files(manifest, profile=None):
    """The file list one deployment profile owns (issue #573).

    A portable package owns the whole manifest: launchers, the aliyun updater
    units and the bundled pricing snapshot are all part of it. An image /
    rootfs deployment only owns the app layer it runs, and writing the rest
    into it creates files the image never had - `pricing/pricing.json` then
    shadows the snapshot inlined in wb_pricing.py with nothing to keep the two
    in sync. `None` keeps the historical full-list behaviour, so an executor
    that predates this feature behaves exactly as before.
    """
    files = manifest["files"]
    if not profile:
        return list(files)
    profiles = manifest.get("profiles")
    if not isinstance(profiles, dict):
        raise UpdateError("更新包不支持部署档位 %s" % profile)
    chosen = profiles.get(profile)
    if not isinstance(chosen, list) or not chosen:
        raise UpdateError("更新包没有部署档位 %s" % profile)
    keep = {rel for rel in chosen if isinstance(rel, str)}
    selected = [rel for rel in files if rel in keep]
    if "wb_proxy.py" not in selected or "dashboard.html" not in selected:
        raise UpdateError("部署档位 %s 缺少应用层文件" % profile)
    return selected


def backup_current(root, package, files, version):
    _managed(files, root)
    # A Python-only release cannot safely run with a stale Go executable.
    if (Path(root, "wb_upgrade.py").is_file() and "wb_proxy.py" in files
            and "wb_upgrade.py" not in files):
        raise UpdateError("目标版本缺少统一启动器，已保留当前版本")
    if "wb_upgrade.py" in files:
        # Reject a partial gateway package before touching the running service.
        required = {"wb_wizard.py", "wb_upgrade_progress.py", "wb_upgrade_backup.py"}
        if not required.issubset(files):
            raise UpdateError("目标版本升级组件不完整")
        for binary in Path(root, "bin").glob("wb-gateway-*"):
            if "bin/" + binary.name not in files:
                raise UpdateError("更新包缺少当前平台的 Go 内核")
    backup = os.path.join(root, UPDATES_DIR, "backup-" + version)
    os.makedirs(backup, exist_ok=True)
    saved, absent = [], []
    for rel in files:
        src = os.path.join(root, *rel.split("/"))
        if not os.path.isfile(src):
            absent.append(rel)
            continue
        dst = os.path.join(backup, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        for attempt in range(20):
            try:
                shutil.copy2(src, dst)
                break
            except PermissionError:
                if not rel.startswith(("bin/wb-tls-bridge-", "bin/wb-gateway-")) or attempt == 19:
                    raise
                time.sleep(0.25)
        saved.append(rel)
    current_manifest = os.path.join(package, MANIFEST_NAME)
    if os.path.isfile(current_manifest):
        shutil.copy2(current_manifest, os.path.join(backup, MANIFEST_NAME))
    with open(os.path.join(backup, "backup.json"), "w",
              encoding="utf-8", newline="\n") as fh:
        # `files` records the set this run actually manages: a profile-filtered
        # update backs up fewer files than the manifest lists, and
        # backup_complete has to compare against this, not the manifest (#573).
        json.dump({"version": version, "files": list(files),
                   "saved": saved, "absent": absent}, fh)
    return backup, saved, absent


def apply_stage(stage, root, package, manifest, files=None):
    _managed(manifest["files"] if files is None else files, root)
    source_root = os.path.join(stage, manifest["root"])
    for rel in (manifest["files"] if files is None else files):
        src = os.path.join(source_root, *rel.split("/"))
        dst = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    shutil.copy2(os.path.join(stage, MANIFEST_NAME),
                 os.path.join(package, MANIFEST_NAME))


def restore_backup(backup, root, package, saved, absent):
    _managed(saved + absent, root)
    _managed(saved, backup)
    for rel in saved:
        src = os.path.join(backup, *rel.split("/"))
        dst = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    for rel in absent:
        path = os.path.join(root, *rel.split("/"))
        try:
            os.remove(path)
        except OSError:
            pass
    backup_manifest = os.path.join(backup, MANIFEST_NAME)
    if os.path.isfile(backup_manifest):
        shutil.copy2(backup_manifest, os.path.join(package, MANIFEST_NAME))


def recover_incomplete(root, package, status_file):
    """Roll back a half-applied update found by the next executor run.

    The supervisor should run the executor before starting the gateway. A
    status still in an active state plus a backup directory means the
    previous run died mid-replace; restoring it is safer than starting the
    mixed tree.
    """
    try:
        with open(status_file, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(state, dict) or state.get("state") not in ACTIVE_STATES:
        return False
    version = str(state.get("version") or "")
    if not version:
        return False
    backup = os.path.join(root, UPDATES_DIR, "backup-" + version)
    try:
        with open(os.path.join(backup, "backup.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError, TypeError):
        return False
    saved = meta.get("saved") if isinstance(meta, dict) else None
    absent = meta.get("absent") if isinstance(meta, dict) else None
    if not isinstance(saved, list) or not isinstance(absent, list):
        return False
    restore_backup(backup, root, package, saved, absent)
    _write_status("rolled_back", version, "上次更新未完成，已回滚",
                  path=status_file)
    return True


# ---- retained backups (rollback) ---------------------------------------------
# A successful update leaves `updates/backup-<version>/` behind. Those folders
# are the only thing a rollback needs, so everything here reads them instead of
# keeping a second copy of the truth: backup.json already lists which files were
# saved and which did not exist before the update.

def backups_dir(root):
    return os.path.join(root, UPDATES_DIR)


def read_backup_meta(backup):
    """(version, saved, absent) from a backup folder, or None when unusable."""
    try:
        with open(os.path.join(backup, "backup.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(meta, dict):
        return None
    version = str(meta.get("version") or "")
    saved = meta.get("saved")
    absent = meta.get("absent")
    if not isinstance(saved, list) or not isinstance(absent, list):
        return None
    if not all(isinstance(x, str) and x for x in saved + absent):
        return None
    try:
        _managed(saved + absent, backup)
    except (UpdateError, OSError):
        return None
    return version, saved, absent


def _served_version(path):
    """`wb-proxy/<version>` out of a wb_proxy.py, or "" when it is not there."""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return ""
    match = re.search(r'server_version\s*=\s*"wb-proxy/([^"]+)"', text)
    return match.group(1) if match else ""


def _backup_managed_files(backup):
    """The file set this backup claims to manage, or None for older backups.

    Backups written before #573 have no `files` key; they were always the full
    manifest, so callers fall back to comparing against that.
    """
    try:
        with open(os.path.join(backup, "backup.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError, TypeError):
        return None
    files = meta.get("files") if isinstance(meta, dict) else None
    if not isinstance(files, list) or not all(isinstance(x, str) for x in files):
        return None
    return files


def backup_version(backup):
    """The version a backup would *restore*, read from its own wb_proxy.py.

    A backup folder is named after the update it was taken for, so its content
    is the version that ran *before* that update: `backup-1.7.25/` holds 1.7.24,
    and restoring it lands on 1.7.24. The folder name is therefore not what a
    user should see — this is.
    """
    return _served_version(os.path.join(backup, "wb_proxy.py"))


def backup_complete(backup, dir_version=None):
    """(ok, reason) — whether this folder can be restored.

    A half-written backup is the one thing a rollback must never pick: it would
    replace a working gateway with a mixed tree. Every check below is cheap and
    reads only what the folder already contains.
    """
    meta = read_backup_meta(backup)
    if meta is None:
        return False, "备份缺少可解析的 backup.json"
    saved_version, saved, absent = meta
    if dir_version is not None and saved_version != dir_version:
        return False, "备份记录的版本与目录名不一致"
    for rel in saved:
        path = os.path.join(backup, *rel.split("/"))
        try:
            # Python 包标记文件（如 wb_webgateway/protocols/__init__.py）在源码树里
            # 本身就是 0 字节，不能因为 size == 0 把正常备份判成不完整（Issue #96）。
            if not os.path.isfile(path) or (
                    os.path.getsize(path) == 0
                    and os.path.basename(path) != "__init__.py"):
                return False, "备份缺少文件 %s" % rel
        except OSError:
            return False, "备份缺少文件 %s" % rel
    if not re.fullmatch(r"\d+\.\d+\.\d+", backup_version(backup)):
        return False, "备份里的 wb_proxy.py 没有可识别的版本"
    # A profile-filtered backup manages fewer files than the manifest lists,
    # so the recorded set wins when the backup has one (#573).
    managed = _backup_managed_files(backup)
    if managed is not None:
        if len(managed) != len(saved) + len(absent):
            return False, "备份文件数与备份记录不一致"
    else:
        manifest = os.path.join(backup, MANIFEST_NAME)
        if os.path.isfile(manifest):
            try:
                with open(manifest, encoding="utf-8") as fh:
                    files = json.load(fh).get("files")
            except (OSError, ValueError, TypeError):
                files = None
            if isinstance(files, list) and len(files) != len(saved) + len(absent):
                return False, "备份文件数与 manifest 不一致"
    return True, ""


def _folder_size(path):
    total = 0
    for base, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def list_backups(root):
    """Every retained backup, newest first, with what the panel needs to show.

    `version` is the version a restore would land on; `dir_version` is the
    folder's own suffix (the update it was taken for) and exists so the caller
    can address the folder without guessing.
    """
    base = backups_dir(root)
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    out = []
    for name in names:
        if not name.startswith(BACKUP_PREFIX):
            continue
        path = os.path.join(base, name)
        if not os.path.isdir(path):
            continue
        dir_version = name[len(BACKUP_PREFIX):]
        if not re.fullmatch(r"\d+\.\d+\.\d+", dir_version):
            continue
        ok, reason = backup_complete(path, dir_version)
        meta = read_backup_meta(path) or ("", [], [])
        try:
            created = time.strftime("%Y-%m-%d %H:%M:%S",
                                    time.localtime(os.path.getmtime(path)))
            mtime = os.path.getmtime(path)
        except OSError:
            created, mtime = "", 0.0
        out.append({
            "version": backup_version(path),
            "dir_version": dir_version,
            "created_at": created,
            "files": len(meta[1]) + len(meta[2]),
            "complete": ok,
            "reason": reason,
            "size_mb": round(_folder_size(path) / (1024.0 * 1024.0), 1),
            "_mtime": mtime,
        })
    out.sort(key=lambda item: item["_mtime"], reverse=True)
    for item in out:
        item.pop("_mtime", None)
    return out


def find_backup(root, version):
    """Path of a complete backup that restores `version`, or None."""
    for entry in list_backups(root):
        if entry["complete"] and entry["version"] == version:
            return os.path.join(backups_dir(root),
                                BACKUP_PREFIX + entry["dir_version"])
    return None


def prune_backups(root, keep):
    """Keep the newest `keep` backups (0 removes them all). Returns the folder
    versions that were deleted, so the caller can log what it dropped."""
    try:
        keep = max(0, int(keep))
    except (TypeError, ValueError):
        keep = 0
    removed = []
    for entry in list_backups(root)[keep:]:
        path = os.path.join(backups_dir(root),
                            BACKUP_PREFIX + entry["dir_version"])
        shutil.rmtree(path, ignore_errors=True)
        removed.append(entry["dir_version"])
    return removed


def keep_backups_setting(root):
    """Retained-backup count from this install's own settings.

    The executors run as the same user as the gateway, so they read the same
    accounts/settings.json the panel writes. A deployment without that file (a
    bare checkout, the systemd layout) simply keeps the default instead of
    failing the update over a missing setting.
    """
    try:
        import wb_settings
        return wb_settings.keep_backups(os.path.join(root, "accounts"))
    except Exception:
        return 1


def cleanup_after_success(root, version, keep):
    """Drop the downloaded zip/stage of `version` and prune old backups.

    Failures are swallowed on purpose: a gateway that is already serving the new
    version must not be reported as failed just because a cleanup step hit a
    read-only file.
    """
    shutil.rmtree(os.path.join(backups_dir(root), version), ignore_errors=True)
    shutil.rmtree(os.path.join(backups_dir(root), SAFETY_DIR), ignore_errors=True)
    try:
        prune_backups(root, keep)
    except OSError:
        pass


def port_open(port):
    try:
        sock = socket.create_connection(("127.0.0.1", int(port)), timeout=0.5)
        sock.close()
        return True
    except OSError:
        return False


def wait_port_free(port, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not port_open(port):
            return True
        time.sleep(0.5)
    return False


def stop_gateway(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(int(pid)), "/F"],
                       capture_output=True, timeout=20)
    else:
        os.kill(int(pid), signal.SIGTERM)


def is_visible_process(pid):
    """True when the gateway runs as python.exe (visible console), not pythonw."""
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % int(pid),
             "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return False
    first = out.strip().split(",")[0].strip('"').lower()
    return first == "python.exe"


def start_service(root, port, lan, visible=False):
    _check_port(port)
    opts = dict(cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True)
    if os.name != "nt":
        script = "start-wb-proxy-lan.sh" if lan else "start-wb-proxy.sh"
        subprocess.Popen([os.path.join(root, script), str(port)],
                         start_new_session=True, **opts)
        return

    entry = os.path.join(root, "wb_upgrade.py")
    if os.path.isfile(entry):
        names = ("python.exe",) if visible else ("pythonw.exe", "python.exe")
        candidates = [os.path.join(root, "python", name) for name in names]
        python = next((path for path in candidates if os.path.isfile(path)), sys.executable)
        cmd = [python, "-X", "utf8", "-u", entry, "--port", str(port)]
        if lan:
            cmd.append("--lan")
    else:
        bat = "start-wb-proxy" + ("-lan" if lan else "") + ("-visible" if visible else "")
        cmd = ["cmd", "/d", "/c", bat + ".bat", str(port)]
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE" if visible else "CREATE_NO_WINDOW", 0)
    return _launch_candidate(cmd, creationflags=flags, env=_restart_env(), **opts)


def _restart_env():
    env = os.environ.copy()
    forced = env.get("WB_UPGRADE_FORCED", "")
    for key in list(env):
        if key.startswith(("WB_WIZARD_", "WB_UPGRADE_", "WB_HANDOFF_")) or key in (
                "WB_GATEWAY_ENGINE", "WB_RESIDENT_WORKER", "WB_GO_PARENT",
                "WB_GATEWAY_DEEP", "WB_GATEWAY_NATIVE_ROUTES"):
            env.pop(key)
    if forced in ("python", "go"):
        env["WB_GATEWAY_ENGINE"] = forced
    return env


def _check_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise UpdateError("无效的网关端口")


def _check_pid(pid):
    if type(pid) is not int or not 1 < pid < 0xffffffff or pid == os.getpid():
        raise UpdateError("无效的网关进程")


def _launch_candidate(cmd, **opts):
    """A private, non-kill-on-close job owns only this restart and descendants."""
    import ctypes
    from ctypes import c_void_p
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = c_void_p
    handle = kernel.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    job = c_void_p(handle)
    try:
        proc = subprocess.Popen(cmd, **opts)
        if not kernel.AssignProcessToJobObject(job, c_void_p(int(proc._handle))):
            error = ctypes.WinError(ctypes.get_last_error())
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise _UncertainExit("无法确认启动器退出，未覆盖程序文件") from exc
            raise error
    except BaseException:
        kernel.CloseHandle(job)
        raise

    def finish(abort):
        try:
            if abort:
                if not kernel.TerminateJobObject(job, 1):
                    raise ctypes.WinError(ctypes.get_last_error())
                proc.wait(timeout=10)
        finally:
            kernel.CloseHandle(job)
    return finish


def _listen_for_stop(pipe, token, manager):
    # The detached helper alone has the write end. It signals only after
    # verifying the package and taking the program snapshot.
    with pipe:
        if pipe.readline(128).strip() != token.encode("ascii"):
            return
    sup = manager.p._HYBRID_SUPERVISOR
    if sup and sup.control.managed_panel:
        sup.control.drain_go(30)
    elif sup:
        sup.shutdown()
    else:
        manager.listener.shutdown()


def _stop_running(pid, port):
    _check_port(port)
    _check_pid(pid)
    if os.name != "nt":
        if pid > 0x7fffffff:
            raise UpdateError("无效的网关进程")
        stop_gateway(pid)
    elif os.environ.get("WB_HANDOFF_TOKEN"):
        if (pid != os.getppid() or str(pid) != os.getenv("WB_HANDOFF_PID")
                or str(port) != os.getenv("WB_HANDOFF_PORT")):
            raise UpdateError("更新助手的父进程或端口不匹配")
        owners = [pid]
        if os.getenv("WB_GO_PARENT") == "1":
            parent = int(os.environ["WB_HANDOFF_GO"])
            _check_pid(parent)
            if parent == pid:
                raise UpdateError("无效的 Go 父进程")
            owners.append(parent)
        _signal_and_wait(owners, os.environ["WB_HANDOFF_TOKEN"])
    elif os.getenv("WB_GO_PARENT") == "1" or os.getenv("WB_UPGRADE_LAUNCH") == "1":
        raise UpdateError("缺少更新助手停服通道")
    # An offline Windows invocation has no authority to kill any process.
    if not wait_port_free(port):
        raise UpdateError("端口 %s 未在超时内释放" % port)


def _signal_and_wait(owners, token):
    """Pin original process handles before requesting shutdown. Never kill by PID."""
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handles = []
    try:
        for pid in owners:
            handle = kernel.OpenProcess(0x00100000, False, ctypes.c_ulong(pid))  # SYNCHRONIZE
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(ctypes.c_void_p(handle))
        print(token, flush=True)
        for handle in handles:
            if kernel.WaitForSingleObject(handle, 60000) != 0:
                raise UpdateError("网关未完全退出，已取消文件替换")
    finally:
        for handle in handles:
            kernel.CloseHandle(handle)


def _retry_locked(fn, *args):
    for attempt in range(21):
        try:
            return fn(*args)
        except OSError as exc:
            if (os.name != "nt" or attempt == 20 or
                    not (isinstance(exc, PermissionError) or getattr(exc, "winerror", 0) in (32, 33))):
                raise
            time.sleep(.25)


class _UncertainExit(UpdateError):
    """No safe fallback until the candidate is known to be stopped."""


def _restart_checked(start, root, port, lan, visible, version):
    finish = start(root, port, lan, visible) if start else None
    ready = False
    try:
        ready = wait_health(port, expect_version=version)
        if not ready:
            raise UpdateError("版本 %s 未在 45 秒内就绪" % version)
    finally:
        if callable(finish):
            try:
                finish(not ready)
            except Exception as exc:
                raise _UncertainExit("无法确认候选进程退出，未覆盖程序文件") from exc


def _recover_service(start, root, port, lan, visible):
    if start is None:
        wait_health(port)
        return
    finish = start(root, port, lan, visible)
    if callable(finish):
        finish(False)
    if not wait_health(port) and callable(finish):
        raise UpdateError("原版本未就绪")


def wait_health(port, timeout=45, expect_version=None):
    """Wait until /health answers 200 — and, when asked, serves `expect_version`.

    A 200 alone does not prove the new code is running: a supervisor that
    restarts the gateway quickly can answer the probe with the *old* process
    before the files are replaced. The version comes from the `Server` header
    (`wb-proxy/1.7.24 Python/3.11.17`); the /health body carries no version.
    """
    want = str(expect_version or "").strip()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/health" % int(port), timeout=2) as resp:
                if resp.status == 200:
                    if not want:
                        return True
                    if _header_version(resp.headers) == want:
                        return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _header_version(headers):
    """`1.7.24` out of a `Server: wb-proxy/1.7.24 Python/3.11` header."""
    try:
        server = str(headers.get("Server") or "")
    except AttributeError:
        return ""
    match = re.search(r"wb-proxy/([0-9][^\s]*)", server)
    return match.group(1) if match else ""


def _version_tuple(tag):
    match = TAG_RE.fullmatch(str(tag or "").strip())
    return tuple(int(x) for x in match.groups()) if match else None


def _spawn_helper(cmd, version, failure):
    """Start the detached helper; a failure is reported as a status, not a raise.

    Both request_* entry points need exactly this, and a helper that never
    starts must leave `failed` behind instead of a status stuck on `queued`.
    """
    kwargs = dict(cwd=app_root(), stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  close_fds=True)
    if os.name == "nt":
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        import threading
        env = dict(os.environ, WB_HANDOFF_LAN=cmd[cmd.index("--lan") + 1])
        kwargs["env"] = env
        manager = getattr(sys.modules.get("wb_proxy"), "_GATEWAY_MANAGER", None)
        if os.name == "nt" and manager is not None:
            token = os.urandom(24).hex()
            env.update(WB_HANDOFF_TOKEN=token, WB_HANDOFF_PID=str(os.getpid()),
                       WB_HANDOFF_PORT=cmd[cmd.index("--port") + 1])
            if env.get("WB_GO_PARENT") == "1":
                sup = manager.p._HYBRID_SUPERVISOR
                if not sup.control.managed_panel or sup.proc.pid != os.getppid():
                    raise UpdateError("无法确认 Go 父进程")
                env["WB_HANDOFF_GO"] = str(sup.proc.pid)
            elif env.get("WB_RESIDENT_WORKER") == "1":
                raise UpdateError("请先停止外部守护进程")
            kwargs["stdout"] = subprocess.PIPE
        proc = subprocess.Popen(cmd, **kwargs)
        if kwargs["stdout"] == subprocess.PIPE:
            threading.Thread(target=_listen_for_stop, args=(proc.stdout, token, manager),
                             daemon=True).start()
    except Exception as exc:
        _write_status("failed", version, "%s: %s" % (failure, exc))
        raise UpdateError("%s: %s" % (failure, exc))


def request_install(tag, current_version, port=8788, lan=False, repo=None):
    if not available():
        raise UpdateError("当前部署不支持便携版一键更新")
    target = _version_tuple(tag)
    from wb_updates import is_newer
    if target is None or not is_newer(tag, current_version):
        raise UpdateError("目标版本无效或不高于当前版本")
    state = status()
    if state.get("state") in ACTIVE_STATES:
        raise UpdateError("已有更新任务正在运行")
    version = "%d.%d.%d" % target
    _write_status("queued", version, "更新任务已排队")
    helper = os.path.join(app_root(), HELPER_NAME)
    cmd = [sys.executable, helper, "--action", "install",
           "--root", app_root(), "--package-root", package_root(),
           "--tag", tag, "--version", version,
           "--port", str(int(port)), "--lan", "1" if lan else "0",
           "--pid", str(os.getpid()), "--repo", repo or REPO_DEFAULT,
           "--keep-backups", str(int(keep_backups_setting(app_root())))]
    _spawn_helper(cmd, version, "无法启动更新助手")
    return {"state": "queued", "version": version, "message": "更新任务已排队"}


def request_rollback(version, current_version, port=8788, lan=False):
    """Queue a restore from a retained backup for the detached helper."""
    if not available():
        raise UpdateError("当前部署不支持便携版一键回退")
    target = _version_tuple("v" + str(version or "").strip().lstrip("v"))
    if target is None:
        raise UpdateError("回退目标版本无效")
    resolved = "%d.%d.%d" % target
    current = _version_tuple("v" + str(current_version or "").strip().lstrip("v"))
    if current is not None and target == current:
        raise UpdateError("回退目标与当前版本相同")
    state = status()
    if state.get("state") in ACTIVE_STATES:
        raise UpdateError("已有更新任务正在运行")
    if not find_backup(app_root(), resolved):
        raise UpdateError("没有可回退到 %s 的完整备份" % resolved)
    _write_status("queued", resolved, "回退任务已排队")
    helper = os.path.join(app_root(), HELPER_NAME)
    cmd = [sys.executable, helper, "--action", "rollback",
           "--root", app_root(), "--package-root", package_root(),
           "--version", resolved,
           "--port", str(int(port)), "--lan", "1" if lan else "0",
           "--pid", str(os.getpid()),
           "--keep-backups", str(int(keep_backups_setting(app_root())))]
    _spawn_helper(cmd, resolved, "无法启动回退助手")
    return {"state": "queued", "version": resolved, "message": "回退任务已排队"}


def run_update(root, package, tag, version, port, lan, pid, repo,
               status_file=None, start_service_fn=_UNSET, keep_backups=1,
               profile=None):
    """Helper entry point: download, verify, apply, restart, roll back.

    `profile` selects a manifest sub-list (see profile_files). Portable
    packages leave it unset; an image / rootfs deployment passes "app" so the
    update only touches the layer that deployment actually runs (#573).
    """
    if start_service_fn is _UNSET:
        start_service_fn = start_service
    state = {"applied": False, "stopped": False, "backup": None,
             "saved": [], "absent": []}

    def mark(name, message=""):
        _write_status(name, version, message, path=status_file)

    try:
        mark("downloading", "正在下载 %s" % tag)
        updates = os.path.join(root, UPDATES_DIR, version)
        try:
            os.makedirs(updates, exist_ok=True)
            probe = os.path.join(updates, ".write-test")
            with open(probe, "wb") as fh:
                fh.write(b"")
            os.remove(probe)
        except OSError as exc:
            raise UpdateError("应用目录不可写: %s" % exc)
        zip_url, sha_url, zip_name = asset_urls(repo or REPO_DEFAULT, tag, version)
        zip_path = os.path.join(updates, zip_name)
        sha_path = os.path.join(updates, "SHA256SUMS")
        proxy = update_proxy_setting(root)
        download(zip_url, zip_path, proxy=proxy, retries=DOWNLOAD_RETRIES)
        download(sha_url, sha_path, proxy=proxy, retries=DOWNLOAD_RETRIES)

        mark("verifying", "正在校验更新包")
        with open(sha_path, encoding="utf-8") as fh:
            expected = parse_checksums(fh.read()).get(zip_name)
        if not expected or sha256_file(zip_path) != expected:
            raise UpdateError("SHA-256 校验失败")
        stage = os.path.join(updates, "stage")
        if os.path.isdir(stage):
            shutil.rmtree(stage)
        zip_manifest = read_zip_manifest(zip_path)
        root_name = zip_manifest.get("root")
        if not isinstance(root_name, str) or not root_name:
            raise UpdateError("更新包缺少 root")
        safe_extract(zip_path, stage, root_name)
        manifest = validate_stage(stage, version, root_name)
        files = profile_files(manifest, profile)

        mark("backing_up", "正在备份程序文件")
        backup, saved, absent = backup_current(root, package,
                                               files, version)
        state.update({"backup": backup, "saved": saved, "absent": absent})

        mark("stopping", "正在停止网关")
        _check_pid(pid)
        _check_port(port)
        visible = is_visible_process(pid)
        _stop_running(pid, port)
        state["stopped"] = True

        if not profile and start_service_fn is not None:
            mark("backing_up", "正在备份账号和用量数据")
            backup_upgrade_data(root)

        mark("applying", "正在安装程序")
        state["applied"] = True  # even a partial copy needs recovery
        _retry_locked(apply_stage, stage, root, package, manifest, files)

        mark("restarting", "正在重启网关")
        _restart_checked(start_service_fn, root, port, lan, visible, version)
        state["stopped"] = state["applied"] = False
        mark("succeeded", "已更新到 %s" % version)
        cleanup_after_success(root, version, keep_backups)
        return 0
    except Exception as exc:
        message = str(exc)[:200]
        if state["stopped"] and not isinstance(exc, _UncertainExit):
            mark("rolling_back", message)
            try:
                if state["applied"]:
                    if start_service_fn is not None and not wait_port_free(port):
                        raise UpdateError("新进程仍在监听，未覆盖程序文件")
                    _retry_locked(restore_backup, state["backup"], root, package,
                                  state["saved"], state["absent"])
                _recover_service(start_service_fn, root, port, lan, visible)
            except Exception as exc2:
                mark("failed", message + " / 回滚失败: " + str(exc2)[:120])
                return 1
            mark("rolled_back", message)
        else:
            mark("failed", message)
        return 1


def _snapshot_live(root, files, target):
    """Copy the live app layer into `target` so a failed rollback can be undone.

    Only the files the backup says it manages are copied: those are exactly the
    ones a restore can touch, so nothing else needs putting back.
    """
    _managed(files, root)
    shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target)
    saved = []
    for rel in files:
        src = os.path.join(root, *rel.split("/"))
        if not os.path.isfile(src):
            continue
        dst = os.path.join(target, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        saved.append(rel)
    return saved


def _restore_snapshot(target, root, files, saved):
    """Put the pre-rollback files back; files that did not exist are removed."""
    for rel in saved:
        src = os.path.join(target, *rel.split("/"))
        dst = os.path.join(root, *rel.split("/"))
        if not os.path.isfile(src):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    for rel in files:
        if rel in saved:
            continue
        path = os.path.join(root, *rel.split("/"))
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def run_rollback(root, package, version, port, pid, status_file=None,
                 start_service_fn=_UNSET, keep_backups=1, lan=None):
    """Restore the app layer from `updates/backup-<version>` and restart.

    The backup is the one a previous successful update left behind, so this is
    the offline counterpart of `run_update()`: nothing is downloaded. The live
    files are copied to a transient folder first (not a retained backup) so a
    rollback that ends in a gateway that will not start can be undone — the
    decision was "no extra backup entry per rollback", not "no way back".
    """
    if start_service_fn is _UNSET:
        start_service_fn = start_service
    if lan is None:
        lan = os.getenv("WB_HANDOFF_LAN") == "1"
    safety = os.path.join(backups_dir(root), SAFETY_DIR)
    live_manifest = os.path.join(package, MANIFEST_NAME)
    saved_manifest = os.path.join(safety, MANIFEST_NAME)
    state = {"stopped": False, "applied": False, "files": [], "saved": []}
    visible = False

    def mark(name, message=""):
        _write_status(name, version, message, path=status_file)

    try:
        backup = find_backup(root, version)
        if not backup:
            raise UpdateError("没有可回退到 %s 的备份" % version)
        meta = read_backup_meta(backup) or ("", [], [])
        _saved_version, saved, absent = meta
        files = list(saved) + list(absent)

        mark("restoring", "正在回退到 %s" % version)
        try:
            state["saved"] = _snapshot_live(root, files, safety)
            state["files"] = files
            if os.path.isfile(live_manifest):
                shutil.copy2(live_manifest, saved_manifest)
        except OSError as exc:
            raise UpdateError("无法备份当前版本: %s" % exc)

        mark("stopping", "正在停止网关")
        _check_pid(pid)
        _check_port(port)
        visible = is_visible_process(pid)
        _stop_running(pid, port)
        state["stopped"] = True

        state["applied"] = True
        _retry_locked(restore_backup, backup, root, package, saved, absent)

        mark("restarting", "正在重启网关")
        _restart_checked(start_service_fn, root, port, lan, visible, version)
        state["stopped"] = state["applied"] = False
        mark("restored", "已回退到 %s" % version)
        cleanup_after_success(root, version, keep_backups)
        return 0
    except Exception as exc:
        message = str(exc)[:200]
        if state["stopped"] and not isinstance(exc, _UncertainExit):
            mark("rolling_back", message)
            try:
                if start_service_fn is not None and not wait_port_free(port):
                    raise UpdateError("新进程仍在监听，未覆盖程序文件")
                _retry_locked(_restore_snapshot, safety, root, state["files"], state["saved"])
                if os.path.isfile(saved_manifest):
                    _retry_locked(shutil.copy2, saved_manifest, live_manifest)
                elif os.path.isfile(live_manifest):
                    os.remove(live_manifest)
                _recover_service(start_service_fn, root, port, lan, visible)
            except Exception as exc2:
                mark("failed", message + " / 恢复原版本失败: " + str(exc2)[:120])
                return 1
            mark("failed", message + " / 已恢复到回退前的版本")
        else:
            mark("failed", message)
        return 1


"""Optional Windows local official turing-sdk auto-feeder (default OFF).

Scans the user's locally installed official WorkBuddy desktop client for
``native/turing-sdk`` and runs this repository's standalone
``scripts/device-token/generate.cjs`` inside a short-lived child process.
Generated tokens are written atomically to the dual-engine shared
``.wb-device-tokens.state`` store (5s hot-read by both Python and Go kernels).

No closed-source SDK, Node binary, or Wine runtime is bundled or downloaded.
Plaintext tokens are never logged or returned in status payloads.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import wb_accounts
import wb_layout
import wb_settings

_SDK_ENTRIES = (
    "index.cjs",
    os.path.join("lib", "index.js"),
    os.path.join("build", "Release", "turing_sdk.node"),
    "turing_sdk.node",
    os.path.join("native", "turing-shield", "lib", "index.js"),
    os.path.join("vendor", "turing", "win32-x64", "turing_sdk.node"),
)
_DOMESTIC_CHANNELS = {109144, 109137}
_TOKEN_REDACT_RE = re.compile(r"v\d+:[A-Za-z0-9+/=._-]{16,}")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def script_path():
    """Return path to scripts/device-token/generate.cjs if present, else ''."""
    for base in (wb_layout.ROOT, wb_layout.APP):
        cand = os.path.join(str(base), "scripts", "device-token", "generate.cjs")
        if os.path.isfile(cand):
            return cand
    return ""


def _version_tuple(name):
    """Parse version directory name into comparable integer tuple."""
    nums = [int(part) for part in re.findall(r"\d+", str(name or ""))]
    return tuple(nums) if nums else (0,)


def _read_sdk_variant(sdk_path):
    """Read domestic/overseas marker from turing-sdk-variant.json if present."""
    if not sdk_path:
        return ""
    base = sdk_path
    try:
        if os.path.isfile(sdk_path):
            base = os.path.dirname(sdk_path)
    except OSError:
        return ""
    for rel in (os.path.join("build", "Release", "turing-sdk-variant.json"),
                "turing-sdk-variant.json"):
        p = os.path.join(base, rel)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict) and isinstance(raw.get("variant"), str):
                return raw["variant"].strip().lower()
        except Exception:
            return ""
    return ""


def _has_sdk_entry(sdk_path):
    """True when sdk_path points to a usable official SDK directory or .node file."""
    if not sdk_path:
        return False
    try:
        if os.path.isfile(sdk_path):
            return sdk_path.lower().endswith(".node")
        if not os.path.isdir(sdk_path):
            return False
    except OSError:
        return False
    return any(os.path.isfile(os.path.join(sdk_path, rel)) for rel in _SDK_ENTRIES)


def _find_runtime_for_sdk(sdk_path, which_fn=shutil.which):
    """Find matching Electron Node runtime (never outer Squirrel launcher) or PATH node.

    Returns (runtime_path, use_electron_node, runtime_kind).
    """
    cur = os.path.abspath(sdk_path)
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    for _ in range(8):
        resources = os.path.join(cur, "resources")
        if os.path.isdir(resources):
            # Prefer sibling WorkBuddy-app.exe; only fall back to WorkBuddy.exe
            # inside a directory that directly owns resources/ (never the outer
            # Squirrel stub launcher which opens GUI/hangs under ELECTRON_RUN_AS_NODE).
            for exe_name in ("WorkBuddy-app.exe", "WorkBuddy.exe"):
                cand = os.path.join(cur, exe_name)
                if os.path.isfile(cand):
                    return cand, True, "electron"
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    node_bin = which_fn("node") if which_fn else ""
    if node_bin:
        return node_bin, False, "node"
    return "", False, "none"


def _candidate_roots(env):
    roots = []
    seen = set()
    for raw in (
        os.path.join(env.get("LOCALAPPDATA", ""), "Programs", "WorkBuddy") if env.get("LOCALAPPDATA") else "",
        os.path.join(env.get("LOCALAPPDATA", ""), "WorkBuddy") if env.get("LOCALAPPDATA") else "",
        os.path.join(env.get("ProgramFiles", ""), "WorkBuddy") if env.get("ProgramFiles") else "",
        os.path.join(env.get("ProgramFiles(x86)", ""), "WorkBuddy") if env.get("ProgramFiles(x86)") else "",
    ):
        if not raw or not os.path.isdir(raw):
            continue
        key = os.path.normcase(os.path.abspath(raw))
        if key in seen:
            continue
        seen.add(key)
        roots.append(raw)
    return roots


def _gather_sdk_candidates(roots):
    found = []
    seen = set()
    turing_rel = os.path.join("resources", "app.asar.unpacked", "native", "turing-sdk")

    def add(sdk_dir, app_ver):
        if not _has_sdk_entry(sdk_dir):
            return
        key = os.path.normcase(os.path.abspath(sdk_dir))
        if key in seen:
            return
        seen.add(key)
        found.append((sdk_dir, app_ver))

    for root in roots:
        versions_dir = os.path.join(root, "versions")
        if os.path.isdir(versions_dir):
            try:
                entries = sorted(os.listdir(versions_dir))
            except OSError:
                entries = []
            for name in entries:
                ver_dir = os.path.join(versions_dir, name)
                if os.path.isdir(ver_dir):
                    add(os.path.join(ver_dir, turing_rel), name)
        add(os.path.join(root, turing_rel), "")
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            entries = []
        for name in entries:
            if name.lower().startswith("app-"):
                ver_dir = os.path.join(root, name)
                if os.path.isdir(ver_dir):
                    add(os.path.join(ver_dir, turing_rel), name[4:])
    return found


def detect_local_sdk(sdk_override="", client="workbuddy", env=None, platform_name=None,
                     which_fn=shutil.which, script_override=None):
    """Detect a usable local official Turing SDK and matching runtime (no subprocess)."""
    env = os.environ if env is None else env
    plat = sys.platform if platform_name is None else platform_name
    override = str(sdk_override or "").strip()
    script = script_path() if script_override is None else str(script_override or "")
    base = {
        "supported": (plat == "win32") or bool(override),
        "found": False,
        "sdk_dir": "",
        "runtime_path": "",
        "runtime_kind": "none",
        "use_electron_node": False,
        "variant": "",
        "app_version": "",
        "script_path": script,
        "reason": "",
    }

    if override:
        if not _has_sdk_entry(override):
            base["sdk_dir"] = override
            base["reason"] = "指定的 SDK 目录不存在或缺少入口文件（index.cjs / turing_sdk.node）"
            return base
        variant = _read_sdk_variant(override)
        rt_path, use_electron, rt_kind = _find_runtime_for_sdk(override, which_fn=which_fn)
        base.update({
            "sdk_dir": override,
            "variant": variant,
            "runtime_path": rt_path,
            "runtime_kind": rt_kind,
            "use_electron_node": use_electron,
        })
        if not script:
            base["reason"] = "缺少 scripts/device-token/generate.cjs 脚本"
            return base
        if not rt_path:
            base["reason"] = "未找到可用的 Electron / Node 运行时"
            return base
        base["found"] = True
        return base

    if plat != "win32":
        base["supported"] = False
        base["reason"] = "仅支持 Windows 本机自动探测；Linux / Docker 请使用外部脚本或 Wine 伴生容器"
        return base

    roots = _candidate_roots(env)
    candidates = _gather_sdk_candidates(roots)
    if not candidates:
        base["reason"] = "未检测到本机官方 WorkBuddy native/turing-sdk（可手动指定目录）"
        return base

    enriched = []
    for sdk_dir, app_ver in candidates:
        variant = _read_sdk_variant(sdk_dir)
        rt_path, use_electron, rt_kind = _find_runtime_for_sdk(sdk_dir, which_fn=which_fn)
        enriched.append({
            "sdk_dir": sdk_dir,
            "app_version": app_ver,
            "variant": variant,
            "runtime_path": rt_path,
            "use_electron_node": use_electron,
            "runtime_kind": rt_kind,
        })

    # Prefer domestic/unmarked over overseas for CN WorkBuddy feeding.
    domestic_or_plain = [c for c in enriched if c["variant"] != "overseas"]
    if not domestic_or_plain and client == "workbuddy":
        only = enriched[0]
        base.update({
            "sdk_dir": only["sdk_dir"],
            "app_version": only["app_version"],
            "variant": only["variant"],
            "runtime_path": only["runtime_path"],
            "runtime_kind": only["runtime_kind"],
            "use_electron_node": only["use_electron_node"],
            "reason": "仅检测到国际版（overseas）SDK，国内版渠道不能混用；请安装国内版 WorkBuddy 或手动指定国内版 SDK 目录",
        })
        return base

    pool = domestic_or_plain or enriched
    pool.sort(
        key=lambda c: (
            1 if c["variant"] == "domestic" else 0,
            1 if c["use_electron_node"] else 0,
            _version_tuple(c["app_version"]),
        ),
        reverse=True,
    )
    best = pool[0]
    base.update({
        "sdk_dir": best["sdk_dir"],
        "app_version": best["app_version"],
        "variant": best["variant"],
        "runtime_path": best["runtime_path"],
        "runtime_kind": best["runtime_kind"],
        "use_electron_node": best["use_electron_node"],
    })
    if not script:
        base["reason"] = "缺少 scripts/device-token/generate.cjs 脚本"
        return base
    if not best["runtime_path"]:
        base["reason"] = "未找到可用的 Electron / Node 运行时"
        return base
    base["found"] = True
    return base


def _sanitize_error(text):
    cleaned = _TOKEN_REDACT_RE.sub("<redacted>", str(text or "")).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned[:200]


def _default_run_subprocess(cmd, env, timeout):
    kwargs = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


class LocalDeviceTokenFeeder:
    """Background daemon that periodically refreshes X-Device-Token via local SDK."""

    def __init__(self, accounts_dir, log=None, runner=None, detect_fn=None):
        self.accounts_dir = accounts_dir
        self._log = log or (lambda _msg: None)
        self._runner = runner or _default_run_subprocess
        self._detect_fn = detect_fn or detect_local_sdk
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._detected = None
        self._state = "disabled"
        self._last_ok_at = 0
        self._last_error = ""
        self._last_length = 0
        self._last_prefix = ""
        self._consecutive_failures = 0
        self._next_run_at = 0.0

    def log(self, msg):
        try:
            self._log(msg)
        except Exception:
            pass

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(
                target=self._loop, name="wb-devtok-feeder", daemon=True
            )
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def wake(self):
        with self._lock:
            self._detected = None
            self._next_run_at = 0.0
        self._wake.set()

    def is_alive(self):
        t = self._thread
        return bool(t is not None and t.is_alive())

    def join(self, timeout=None):
        t = self._thread
        if t is not None:
            t.join(timeout)

    def _loop(self):
        while not self._stop.is_set():
            try:
                cfg = wb_settings.device_token_feeder_config(self.accounts_dir)
            except Exception:
                cfg = dict(wb_settings.DEVICE_TOKEN_FEEDER_DEFAULTS)
            if not cfg.get("enabled"):
                with self._lock:
                    self._state = "disabled"
                    self._next_run_at = 0.0
                self._wake.wait()
                self._wake.clear()
                continue
            now = time.time()
            with self._lock:
                due_at = self._next_run_at
            wait_s = max(0.0, due_at - now)
            if wait_s > 0:
                self._wake.wait(wait_s)
                self._wake.clear()
                continue
            ok, _status = self.refresh_once(force=False)
            interval = int(cfg.get("interval_seconds") or 240)
            with self._lock:
                if ok:
                    self._next_run_at = time.time() + interval
                else:
                    fails = max(1, self._consecutive_failures)
                    backoff = min(interval, 60 * (2 ** min(fails - 1, 2)))
                    self._next_run_at = time.time() + backoff

    def detect(self):
        try:
            cfg = wb_settings.device_token_feeder_config(self.accounts_dir)
        except Exception:
            cfg = dict(wb_settings.DEVICE_TOKEN_FEEDER_DEFAULTS)
        info = self._detect_fn(sdk_override=cfg["sdk_dir"], client=cfg["client"])
        with self._lock:
            self._detected = dict(info)
        return self.status(redetect=False)

    def _cleanup_tmp(self, tmp_path):
        if not tmp_path:
            return
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        parent = os.path.dirname(tmp_path)
        prefix = os.path.basename(tmp_path) + "."
        try:
            for name in os.listdir(parent):
                if name.startswith(prefix) and name.endswith(".tmp"):
                    try:
                        os.unlink(os.path.join(parent, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def refresh_once(self, force=False):
        if not self._refresh_lock.acquire(blocking=False):
            return False, self.status(redetect=False)
        tmp_path = ""
        try:
            cfg = wb_settings.device_token_feeder_config(self.accounts_dir)
            if not force and not cfg.get("enabled"):
                with self._lock:
                    self._state = "disabled"
                return False, self.status(redetect=False)

            info = self._detect_fn(sdk_override=cfg["sdk_dir"], client=cfg["client"])
            with self._lock:
                self._detected = dict(info)
            if not info.get("found"):
                err = info.get("reason") or "未找到可用的本机 SDK"
                with self._lock:
                    self._state = "unavailable"
                    self._last_error = err
                    self._consecutive_failures += 1
                self.log("跳过刷新：%s" % err)
                return False, self.status(redetect=False)

            os.makedirs(self.accounts_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=".wb-autofeed-", suffix=".tmp", dir=self.accounts_dir
            )
            os.close(fd)

            cmd = [
                info["runtime_path"],
                info["script_path"],
                "--client", cfg["client"],
                "--sdk", info["sdk_dir"],
                "--out", tmp_path,
                "--timeout-ms", "15000",
            ]
            sub_env = os.environ.copy()
            if info.get("use_electron_node"):
                sub_env["ELECTRON_RUN_AS_NODE"] = "1"
            else:
                sub_env.pop("ELECTRON_RUN_AS_NODE", None)

            proc = self._runner(cmd, sub_env, 25)
            rc = getattr(proc, "returncode", 1)
            if rc != 0:
                stderr = _sanitize_error(getattr(proc, "stderr", "") or getattr(proc, "stdout", ""))
                err = stderr or ("子进程退出码 %s" % rc)
                with self._lock:
                    self._state = "error"
                    self._last_error = err
                    self._consecutive_failures += 1
                self.log("刷新失败：%s" % err)
                return False, self.status(redetect=False)

            with open(tmp_path, encoding="utf-8") as fh:
                raw_tok = fh.read()
            clean_tok = wb_accounts.clean_device_token(raw_tok)
            effective_ttl = min(
                wb_accounts._DEVICE_TOKEN_MAX_TTL_SECONDS,
                max(int(cfg["ttl_seconds"]), int(cfg["interval_seconds"]) + 60),
            )
            wb_accounts.set_pushed_device_token(
                self.accounts_dir, clean_tok, uid="", ttl_seconds=effective_ttl
            )
            now = int(time.time())
            prefix = (clean_tok[:6] + "...") if len(clean_tok) >= 10 else ""
            with self._lock:
                self._state = "ok"
                self._last_ok_at = now
                self._last_error = ""
                self._last_length = len(clean_tok)
                self._last_prefix = prefix
                self._consecutive_failures = 0
                if cfg.get("enabled"):
                    self._next_run_at = time.time() + int(cfg["interval_seconds"])
            self.log("本机自动供给刷新成功（%d 字节，TTL %ds）" % (len(clean_tok), effective_ttl))
            return True, self.status(redetect=False)
        except Exception as exc:
            err = _sanitize_error(exc) or type(exc).__name__
            with self._lock:
                self._state = "error"
                self._last_error = err
                self._consecutive_failures += 1
            self.log("刷新异常：%s" % err)
            return False, self.status(redetect=False)
        finally:
            self._cleanup_tmp(tmp_path)
            self._refresh_lock.release()

    def status(self, redetect=False):
        try:
            cfg = wb_settings.device_token_feeder_config(self.accounts_dir)
        except Exception:
            cfg = dict(wb_settings.DEVICE_TOKEN_FEEDER_DEFAULTS)
        with self._lock:
            det = dict(self._detected) if self._detected is not None else None
        if redetect or det is None:
            try:
                det = dict(self._detect_fn(sdk_override=cfg["sdk_dir"], client=cfg["client"]))
            except Exception as exc:
                det = {
                    "supported": False,
                    "found": False,
                    "sdk_dir": "",
                    "runtime_path": "",
                    "runtime_kind": "none",
                    "use_electron_node": False,
                    "variant": "",
                    "app_version": "",
                    "script_path": "",
                    "reason": _sanitize_error(exc),
                }
            with self._lock:
                self._detected = dict(det)
        with self._lock:
            state = self._state if cfg.get("enabled") or self._state in ("ok", "error", "unavailable") else "disabled"
            return {
                "enabled": bool(cfg["enabled"]),
                "interval_seconds": int(cfg["interval_seconds"]),
                "ttl_seconds": int(cfg["ttl_seconds"]),
                "sdk_dir": str(cfg["sdk_dir"]),
                "client": str(cfg["client"]),
                "supported": bool(det.get("supported")),
                "found": bool(det.get("found")),
                "detected_sdk_dir": str(det.get("sdk_dir") or ""),
                "detected_runtime_kind": str(det.get("runtime_kind") or "none"),
                "detected_app_version": str(det.get("app_version") or ""),
                "detected_variant": str(det.get("variant") or ""),
                "reason": str(det.get("reason") or ""),
                "state": state,
                "running": self.is_alive() and bool(cfg.get("enabled")),
                "last_ok_at": int(self._last_ok_at),
                "last_error": str(self._last_error),
                "last_length": int(self._last_length),
                "last_prefix": str(self._last_prefix),
                "consecutive_failures": int(self._consecutive_failures),
                "next_run_at": int(self._next_run_at) if self._next_run_at > 0 else 0,
            }

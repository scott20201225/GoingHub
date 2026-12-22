# -*- coding: utf-8 -*-
"""Daily-claim agent for Raccoon accounts (own accounts only).

Requires an explicitly configured Playwright interpreter and Chromium. If the
official page presents human verification, the run stops for manual handling.

Flow per account:
    probe (GET setting_info) -> claimable -> official page claim -> re-probe

Usage:
    python wb_raccoon_claim_agent.py [--uids 1,2] [--headless] [--dry-run]
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import wb_raccoon as R  # noqa: E402
from wb_raccoon_claim_live import PROFILES, run  # noqa: E402

DEFAULT_ACCOUNTS = os.environ.get("WB_ACCOUNTS_DIR", "")
DEFAULT_PROFILE_ROOT = os.path.join(DEFAULT_ACCOUNTS or os.getcwd(), "raccoon-claim-profile")
DEFAULT_EXECUTABLE = os.environ.get("WB_RACCOON_BROWSER", "")
DEFAULT_PYTHON = os.environ.get("WB_RACCOON_CLAIM_PYTHON", "")


def _playwright_available():
    try:
        __import__("playwright.sync_api")
        return True
    except Exception:
        return False


def _claim_via_subprocess(directory, uid, headless, profiles=None):
    """Run the agent with the Playwright interpreter, preserving failures."""
    import subprocess
    import tempfile
    if not DEFAULT_PYTHON or not os.path.isfile(DEFAULT_PYTHON):
        return {"ok": False, "stage": "error",
                "message": "当前解释器缺少 playwright，且找不到备用解释器"}
    handle, path = tempfile.mkstemp(prefix="wb-claim-", suffix=".json")
    os.close(handle)
    agent_path = os.path.abspath(os.path.realpath(__file__))
    args = [DEFAULT_PYTHON, "-u", agent_path,
            "--accounts-dir", directory, "--uids", str(uid), "--output", path,
            "--profile", DEFAULT_PROFILE_ROOT, "--executable", DEFAULT_EXECUTABLE]
    if profiles:
        args.extend(["--profiles", ",".join(p["name"] for p in profiles)])
    if headless:
        args.append("--headless")
    env = os.environ.copy()
    env.update(_display_env())
    try:
        # pythonw 父进程下控制台子进程会弹可见窗口（管道接走 stdio 也挡不住）；
        # 有控制台时返回 0，行为不变。
        import ctypes
        flags = 0
        if os.name == "nt":
            k32 = ctypes.windll.kernel32
            k32.GetConsoleWindow.restype = ctypes.c_void_p
            if not k32.GetConsoleWindow():
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(args, timeout=1200, capture_output=True, text=True,
                              env=env, creationflags=flags)
        report_text = ""
        if os.path.isfile(path):
            with open(path, encoding="utf8") as fh:
                report_text = fh.read().strip()
        if not report_text:
            # Only use stdout as a fallback; the report is always a whole JSON object.
            report_text = proc.stdout.strip().rsplit("\n", 1)[-1]
        report = json.loads(report_text)
        if not report:
            raise ValueError("子进程没有返回领取报告")
        entries = report.get("accounts") or []
        entry = entries[0] if entries else {}
        stage = entry.get("stage") or "error"
        if stage == "error" and not entry.get("message"):
            entry["message"] = str(proc.stderr or proc.stdout or "领取子进程失败")[-500:]
        ok = stage == "claimed" or stage.startswith("skip") or stage == "already_claimed"
        return {"ok": bool(ok), "stage": stage, "uid": uid,
                "claim": entry.get("claim"),
                "after": {"status": entry.get("after")},
                "credits": entry.get("credits"),
                "message": str(entry.get("message") or entry.get("error") or "")[:500],
                "attempts": entry.get("attempts"),
                "exit_code": proc.returncode}
    except (OSError, ValueError) as exc:
        return {"ok": False, "stage": "error", "uid": uid, "message": str(exc)[:500]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "stage": "error", "uid": uid,
                "message": "领取超过 20 分钟，请检查浏览器窗口和代理出口"}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _display_env():
    """The gateway service has no DISPLAY; a headed browser still needs one."""
    env = {}
    if os.name == "posix":
        if not os.environ.get("DISPLAY"):
            env["DISPLAY"] = ":0"
        if os.environ.get("XDG_RUNTIME_DIR") is None:
            env["XDG_RUNTIME_DIR"] = "/run/user/%d" % os.getuid()
    return env


def _claim_lock_acquire(lock):
    """Cross-platform advisory lock; never leave a lock held on import failure."""
    if os.name == "nt":
        import msvcrt
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _claim_lock_release(lock):
    if os.name == "nt":
        import msvcrt
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def claim_uid(cfg, uid, headless=False, profiles=None, accounts_dir=""):
    """Claim one account, serializing panel and scheduled calls across processes."""
    directory = accounts_dir or cfg.get("accounts_dir") or DEFAULT_ACCOUNTS
    if not directory:
        return {"ok": False, "stage": "error", "uid": uid,
                "message": "未配置账号目录"}
    directory = os.path.abspath(directory)
    uid_key = str(uid or "").strip()
    if not uid_key or os.path.basename(uid_key) != uid_key or uid_key in (".", "..") or "/" in uid_key or "\\" in uid_key:
        return {"ok": False, "stage": "invalid", "uid": uid,
                "message": "无效的账号 ID"}
    lock_path = os.path.join(directory, "raccoon", "daily-claim-%s.lock" % uid_key)
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a+", encoding="utf8") as lock:
        try:
            _claim_lock_acquire(lock)
        except (BlockingIOError, OSError):
            return {"ok": False, "stage": "busy", "uid": uid,
                    "message": "该账号正在领取中"}
        try:
            if not _playwright_available():
                return _claim_via_subprocess(
                    directory, uid, headless, profiles)
            return _claim_in_process(
                directory, uid, headless, profiles)
        finally:
            _claim_lock_release(lock)


def _claim_in_process(directory, uid, headless, profiles):
    cfg = R.load_config(directory)
    pool = R.pool_for(directory, trigger_auto=False)
    acct = pool.get(uid)
    if acct is None:
        return {"ok": False, "stage": "error", "uid": uid,
                "message": "账号不在池中"}
    try:
        probe = R.checkin(cfg, uid)
    except Exception as exc:
        return {"ok": False, "stage": "probe_error", "uid": uid,
                "message": str(exc)[:500]}
    if probe.get("status") != "claimable":
        return {"ok": True, "stage": "skip_%s" % (probe.get("status") or "unknown"),
                "uid": uid, "credits": probe.get("credits"),
                "after": {"status": probe.get("status")}}
    previous = {}
    for key, value in _display_env().items():
        previous[key] = os.environ.get(key)
        os.environ[key] = value
    try:
        result = run(uid, directory, DEFAULT_PROFILE_ROOT, DEFAULT_EXECUTABLE,
                     headless=headless, wait_human=False, output="",
                     profiles=profiles)
        if result.get("ok"):
            probe = R.checkin(cfg, uid)
            result["credits"] = probe.get("credits")
            result["after"] = {"status": probe.get("status")}
        return result
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


def _targets(pool, uids):
    wanted = {u.strip() for u in (uids or "").split(",") if u.strip()} or None
    for acct in list(pool.accounts):
        if wanted is not None and acct.uid not in wanted:
            continue
        if acct.disabled or not getattr(acct, "tasks_enabled", True):
            continue
        yield acct


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts-dir", default=DEFAULT_ACCOUNTS)
    parser.add_argument("--profile", default=DEFAULT_PROFILE_ROOT)
    parser.add_argument("--executable", default=DEFAULT_EXECUTABLE)
    parser.add_argument("--uids", default="")
    parser.add_argument("--profiles", default="chrome-desktop,iphone-safari")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", default="")
    args = parser.parse_args(argv)

    if not args.accounts_dir or not args.executable:
        parser.error("必须配置 --accounts-dir 和 --executable")
    shapes = [p for p in PROFILES
              if p["name"] in [n.strip() for n in args.profiles.split(",")]]
    cfg = R.load_config(args.accounts_dir)
    pool = R.pool_for(args.accounts_dir, trigger_auto=False)
    report = {"started_at": R._beijing_iso(), "headless": bool(args.headless),
              "accounts": []}
    now = time.time()
    for acct in _targets(pool, args.uids):
        entry = {"uid": acct.uid[:8], "stage": "start"}
        if acct.cool_until and acct.cool_until > now:
            entry["stage"] = "cooldown"
            report["accounts"].append(entry)
            _log("%s 冷却中，跳过" % acct.uid[:8])
            continue
        try:
            probe = R.checkin(cfg, acct.uid)
        except Exception as exc:
            entry.update(stage="probe_error", error=str(exc)[:300])
            report["accounts"].append(entry)
            _log("%s 探测失败: %s" % (acct.uid[:8], exc))
            continue
        entry["probe"] = {"status": probe.get("status"),
                          "credits": probe.get("credits")}
        if probe.get("status") != "claimable":
            entry["stage"] = "skip_%s" % (probe.get("status") or "unknown")
            report["accounts"].append(entry)
            _log("%s 无需领取（%s）" % (acct.uid[:8], probe.get("status")))
            continue
        if args.dry_run:
            entry["stage"] = "claimable_dry_run"
            report["accounts"].append(entry)
            _log("%s 待领取（dry-run，不启动浏览器）" % acct.uid[:8])
            continue
        result = run(acct.uid, args.accounts_dir, args.profile,
                     args.executable, headless=bool(args.headless),
                     wait_human=False, output="", profiles=shapes)
        entry.update(stage=result.get("stage"), ok=bool(result.get("ok")),
                     claim=result.get("claim"),
                     message=result.get("message") or result.get("error") or "",
                     attempts=result.get("attempts"),
                     after=(result.get("after") or {}).get("status"))
        if result.get("ok"):
            try:
                again = R.checkin(cfg, acct.uid)
                entry["credits"] = again.get("credits")
            except Exception:
                pass
        report["accounts"].append(entry)
        _log("%s -> %s" % (acct.uid[:8], result.get("stage")))
    report["finished_at"] = R._beijing_iso()
    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False))
    claimed = sum(1 for a in report["accounts"] if a.get("stage") == "claimed")
    return 0 if claimed or all(a.get("stage", "").startswith("skip") or
                               a.get("stage") in ("cooldown", "claimable_dry_run")
                               for a in report["accounts"]) else 1


if __name__ == "__main__":
    sys.exit(main())

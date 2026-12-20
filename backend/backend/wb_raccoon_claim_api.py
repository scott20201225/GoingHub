# -*- coding: utf-8 -*-
"""On-demand daily-claim trigger for the management panel.

Runs `wb_raccoon_claim_agent.claim_uid` in a background thread because one
attempt can take 1-3 minutes (headed browser + official page). The panel polls
`status()` instead of holding an HTTP request open.
"""
import threading
import time

_LOCK = threading.Lock()
_JOBS = {}          # uid -> {state, started, finished, result, error}
_KEEP = 600.0       # keep a finished result visible for 10 minutes


def _prune(now):
    for uid, job in list(_JOBS.items()):
        if job.get("state") != "running" and now - job.get("finished", now) > _KEEP:
            _JOBS.pop(uid, None)


def _worker(cfg, uid):
    from wb_raccoon_claim_agent import claim_uid
    try:
        result = claim_uid(cfg, uid)
        job = {"state": "done", "finished": time.time(), "result": result}
    except Exception as exc:                      # noqa: BLE001 - reported to the panel
        job = {"state": "failed", "finished": time.time(),
               "error": str(exc)[:400]}
    with _LOCK:
        _JOBS[uid] = job


def start(cfg, uid):
    """Kick off one claim; returns the current job view without waiting."""
    key = str(uid or "").strip()
    if not key:
        return {"ok": False, "status": "invalid", "message": "uid required"}
    now = time.time()
    with _LOCK:
        _prune(now)
        job = _JOBS.get(key)
        if job and job.get("state") == "running":
            return {"ok": False, "status": "running", "uid": key,
                    "message": "该账号正在领取中"}
        _JOBS[key] = {"state": "running", "started": now}
    threading.Thread(target=_worker, args=(cfg, key),
                     name="raccoon-claim-%s" % key[-6:], daemon=True).start()
    return {"ok": True, "status": "started", "uid": key,
            "message": "已开始领取，请稍候刷新状态"}


def status(uid=""):
    key = str(uid or "").strip()
    now = time.time()
    with _LOCK:
        _prune(now)
        if key:
            job = _JOBS.get(key)
            if not job:
                return {"ok": True, "uid": key, "status": "idle"}
            view = dict(job)
            view.update(ok=True, uid=key, status=job.get("state"))
            return view
        return {"ok": True, "jobs": [
            {"uid": u, "status": j.get("state"),
             "result": j.get("result"), "error": j.get("error")}
            for u, j in sorted(_JOBS.items())]}

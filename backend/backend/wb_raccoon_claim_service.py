# -*- coding: utf-8 -*-
"""Explicitly injected, in-process facade for the daily-claim worker.

There is intentionally no public HTTP route, account-directory reader or
scheduler registration in this mock-first stage. Tests inject synthetic
factories; a later account integration must opt in separately.
"""
import threading

from wb_raccoon_claim_worker import DailyClaimWorker, outcome


class ClaimService:
    def __init__(self, probe_factory, session_factory):
        self.probe_factory = probe_factory
        self.session_factory = session_factory
        self._lock = threading.Lock()
        self._workers = {}

    def run(self, uid, cooldown=False):
        key = str(uid or "").strip()
        if not key:
            return outcome("failed", "uid required")
        with self._lock:
            if key in self._workers:
                return outcome("busy", "该账号已有领取工作器在运行")
            worker = DailyClaimWorker(self.probe_factory(key),
                                      session_factory=lambda: self.session_factory(key),
                                      cooldown=cooldown)
            self._workers[key] = worker
        try:
            result = worker.run()
            result["uid"] = key
            return result
        finally:
            with self._lock:
                self._workers.pop(key, None)

    def running(self):
        with self._lock:
            return sorted(self._workers)

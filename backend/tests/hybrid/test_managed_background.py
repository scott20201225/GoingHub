"""Synthetic managed-panel lifecycle checks. No public listener or upstream."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_accounts
import wb_pricing
import wb_proxy as proxy
import wb_scheduler


class ManagedBackground(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"WB_GO_PARENT": "1", "WB_RESIDENT_WORKER": "1"})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = SimpleNamespace(dir=tmp.name, accounts=[], _lock=threading.RLock())
        (self.root / "settings.json").write_text(json.dumps({
            "scheduler_enabled": False, "daily_activity": False,
            "credits_refresh_hours": 0, "pricing_enabled": False,
        }), encoding="utf8")
        logger = patch.object(wb_scheduler.wb_tasks, "set_logger")
        logger.start()
        self.addCleanup(logger.stop)

    @patch.dict(os.environ, {"WB_CREDIT_AUTO_SYNC": "1"})
    def test_lifecycle_only_after_attach_once_and_stop(self):
        server = object.__new__(proxy.GatewayServer)
        server.managed_panel = True
        manager = SimpleNamespace(listener=None, state="starting")
        scheduler = wb_scheduler.Scheduler(self.pool)
        credits = wb_accounts.CreditsRefresher(self.pool)
        pricing = wb_pricing.PriceRefresher(0)
        import wb_credit_sync
        sync = wb_credit_sync.CreditAutoSync(SimpleNamespace())
        jobs = scheduler, credits, pricing, sync
        with patch.multiple(proxy, _GATEWAY_MANAGER=manager, _HYBRID_CONTROL=None,
                            SCHEDULER=scheduler, CREDITS_REFRESHER=credits, PRICING=pricing,
                            CREDIT_AUTO_SYNC=sync), \
                patch.object(wb_pricing, "pricing_enabled", return_value=False), \
                patch.object(wb_pricing, "fetch_openrouter") as fetch, \
                patch.object(scheduler, "_execute_cycle") as cycle:
            try:
                server.service_actions()
                self.assertFalse(any(job.is_alive() for job in jobs))
                manager.listener, manager.state = server, "running"
                server.service_actions()
                self.assertFalse(any(job.is_alive() for job in jobs))
                proxy._HYBRID_CONTROL = SimpleNamespace(managed_panel=True)
                server.service_actions()
                worker = scheduler._thread
                server.service_actions()
                scheduler.start()
                self.assertIs(scheduler._thread, worker)
                self.assertTrue(all(job.is_alive() for job in jobs))
            finally:
                server._stop_background()
            server._stop_background()
            self.assertFalse(any(job.is_alive() for job in jobs))
            self.assertFalse(scheduler.enabled)
            cycle.assert_not_called()
            fetch.assert_not_called()

    def test_no_startup_or_probe_when_disabled(self):
        scheduler = wb_scheduler.Scheduler(self.pool)
        with patch.object(scheduler._stop_event, "wait", side_effect=[False, True]) as wait, \
                patch.object(scheduler._stop_event, "is_set", return_value=True), \
                patch.object(scheduler, "_execute_cycle") as cycle:
            scheduler._run_loop()
            wait.assert_called_once_with(10)
            scheduler._run_quota_scans()
            cycle.assert_not_called()
            self.assertIsNone(scheduler._probe_thread)
            self.assertIsNone(scheduler._scan_thread)

    def test_scheduled_checkin_uses_rotated_credentials_without_refresh(self):
        path = self.root / "fixture.json"
        row = dict(uid="fixture", realm="cn", accessToken="old", refreshToken="old-refresh",
                   expiresAt=int(time.time())-10, enabled=True, tasksEnabled=True)
        account = wb_accounts.Account(row, str(path))
        self.pool.accounts.append(account)
        row.update(accessToken="rotated", refreshToken="replaced", expiresAt=int(time.time())+600)
        path.write_text(json.dumps(row), encoding="utf8")
        scheduler = wb_scheduler.Scheduler(self.pool)
        scheduler.enabled = True
        scheduler.checkin_hours = scheduler.keepalive_hours = [time.localtime().tm_hour]
        scheduler.travel_hours = scheduler.cat_hours = []
        scheduler.codearts_checkin_hours = scheduler.raccoon_checkin_hours = []
        with patch.object(scheduler, "_pause"), patch.object(account, "refresh") as refresh, \
                patch.object(account, "can_checkin", return_value=True), \
                patch.object(account, "can_report_activity", return_value=False), \
                patch.object(account, "checkin", return_value={"ok": True}) as checkin, \
                patch.object(proxy, "restriction_hold_remaining", return_value=0), \
                patch.object(proxy, "record_usage") as record:
            scheduler._execute_cycle()
            checkin.assert_called_once_with(trigger="scheduler")
            self.assertEqual(account.access_token, "rotated")
            refresh.assert_not_called()
            record.assert_not_called()
            account.tasks_enabled = False
            scheduler._execute_cycle()
            self.assertEqual(checkin.call_count, 1)

    def test_zero_credit_ttl_blocks_even_warm_start(self):
        acc = SimpleNamespace(uid="a", enabled=True, access_token="fixture", credits={},
                              fetch_credits=Mock(return_value={"ok": True}))
        self.pool.accounts.append(acc)
        job = wb_accounts.CreditsRefresher(self.pool, warm_start=True, warm_gap=0)
        self.assertEqual(job.warm_sweep(), 0)
        self.assertIsNone(job.refresh_once())
        acc.fetch_credits.assert_not_called()
        with patch.object(job, "ttl_seconds", return_value=3600):
            self.assertEqual(job.warm_sweep(), 1)
            job.stop()
            self.assertIsNone(job.refresh_once())
        acc.fetch_credits.assert_called_once_with()

    def test_pricing_resumes_once_after_enable(self):
        job = wb_pricing.PriceRefresher(30)
        parked, refreshed = threading.Event(), threading.Event()
        enabled = threading.Event()

        def pricing_enabled():
            if not enabled.is_set():
                parked.set()
                return False
            return True

        with patch.object(wb_pricing, "pricing_enabled", side_effect=pricing_enabled), \
                patch.object(job, "run_once", side_effect=refreshed.set) as fetch:
            job.start()
            try:
                self.assertTrue(parked.wait(1))
                fetch.assert_not_called()
                enabled.set()
                job.wake()
                self.assertTrue(refreshed.wait(1))
            finally:
                job.stop()
                job.join(2)
            self.assertFalse(job.is_alive())
            fetch.assert_called_once_with()

    def test_pricing_stop_during_fetch_skips_commit(self):
        job = wb_pricing.PriceRefresher(30)
        with patch.object(wb_pricing, "pricing_enabled", return_value=True), \
                patch.object(wb_pricing, "fetch_openrouter", side_effect=job.stop), \
                patch.object(wb_pricing, "record_policies") as record:
            self.assertFalse(job.run_once()[0])
            record.assert_not_called()


if __name__ == "__main__":
    unittest.main()

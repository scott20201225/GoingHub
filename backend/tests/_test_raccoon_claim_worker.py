# -*- coding: utf-8 -*-
"""Mock-first tests for the Raccoon daily-claim worker.

Run with: python tests/_test_raccoon_claim_worker.py
No account files, real upstream, captcha solving or browser installation.
"""
import os
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_raccoon_claim_worker as W  # noqa: E402


class FakeProbe:
    def __init__(self, states, bill=False):
        self.states = list(states)
        self.bill = bill
        self.calls = 0

    def daily_claim_state(self):
        self.calls += 1
        value = self.states[min(self.calls - 1, len(self.states) - 1)]
        if isinstance(value, Exception):
            raise value
        if value is None:
            return {"enabled": False, "status": "unknown"}
        return dict(value)

    def daily_grant_confirmed(self):
        return self.bill


class FakePage:
    def __init__(self, results):
        self.results = list(results)
        self.prepare_calls = 0
        self.claim_calls = []
        self.closed = False

    def prepare(self):
        self.prepare_calls += 1
        value = self.results[min(self.prepare_calls - 1, len(self.results) - 1)]
        if isinstance(value, Exception):
            raise value
        return dict(value, claim_token="mock-claim-token")

    def claim_on_official_page(self, token):
        self.claim_calls.append(token)
        value = self.results[min(len(self.claim_calls), len(self.results) - 1)]
        if isinstance(value, Exception):
            raise value
        return dict(value)

    def close(self):
        self.closed = True


def state(status, points=300):
    return {"enabled": True, "status": status, "data": {"points": points}}


def run(probe, results=(), **kwargs):
    page = FakePage(results)
    worker = W.DailyClaimWorker(probe, browser=page, wait=lambda _: None,
                                processing_wait=0, **kwargs)
    result = worker.run()
    return result, page, worker


class ClaimWorkerTests(unittest.TestCase):
    def test_claimed_skips_browser(self):
        result, page, _ = run(FakeProbe([state("claimed")]))
        self.assertEqual(result["status"], "already_claimed")
        self.assertTrue(result["ok"])
        self.assertEqual(page.prepare_calls, 0)

    def test_legacy_bill_is_authoritative(self):
        result, page, _ = run(FakeProbe([None], bill=True))
        self.assertEqual(result["status"], "already_claimed")
        self.assertEqual(page.prepare_calls, 0)

    def test_claimable_automatic_success_and_verify(self):
        probe = FakeProbe([state("claimable"), state("claimed")])
        result, page, worker = run(probe, [{"code": 0, "status": "claimed"}])
        self.assertEqual(result["status"], "claimed")
        self.assertTrue(result["ok"])
        self.assertEqual(page.claim_calls, ["mock-claim-token"])
        self.assertTrue(page.closed)
        self.assertEqual([x["phase"] for x in worker.events],
                         ["probe", "prepare", "page_claim", "verify"])

    def test_captcha_is_human_handoff_not_solved(self):
        result, page, worker = run(FakeProbe([state("claimable")]),
                                   [{"code": 0},
                                    {"code": 1000201, "status": "action_required"}])
        self.assertEqual(result["status"], "action_required")
        self.assertFalse(result["ok"])
        self.assertIn("人机验证", result["message"])
        self.assertEqual(page.claim_calls, ["mock-claim-token"])
        self.assertIn("human_required", [x["phase"] for x in worker.events])
        self.assertTrue(page.keep_open)
        self.assertFalse(page.closed)

    def test_processing_never_replays_claim(self):
        probe = FakeProbe([state("claimable"), state("unknown"), state("claimed")])
        result, page, _ = run(probe, [{"code": 0}, {"code": 1000205}])
        self.assertEqual(result["status"], "claimed")
        self.assertEqual(page.prepare_calls, 1)
        self.assertEqual(page.claim_calls, ["mock-claim-token"])

    def test_unknown_result_never_replays_claim(self):
        probe = FakeProbe([state("claimable"), state("unknown")])
        result, page, _ = run(probe, [{"code": 0, "status": "claimed"}],
                              processing_attempts=1)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(page.claim_calls, ["mock-claim-token"])

    def test_already_claimed_from_prepare(self):
        result, page, _ = run(FakeProbe([state("claimable")]), [{"code": 1000204}])
        self.assertEqual(result["status"], "already_claimed")
        self.assertEqual(page.claim_calls, [])

    def test_expired_prepare_retries_once_then_stops(self):
        result, page, _ = run(FakeProbe([state("claimable")]),
                              [{"code": 1000203}, {"code": 1000207}])
        self.assertEqual(result["status"], "not_eligible")
        self.assertEqual(page.prepare_calls, 2)
        self.assertEqual(page.claim_calls, [])

    def test_expired_token_gets_fresh_prepare(self):
        result, page, _ = run(FakeProbe([state("claimable"), state("claimed")]),
                              [{"code": 1000203},
                               {"code": 0},
                               {"code": 0, "status": "claimed"}])
        self.assertEqual(result["status"], "claimed")
        self.assertEqual(page.prepare_calls, 2)
        self.assertEqual(page.claim_calls, ["mock-claim-token"])

    def test_cooldown_and_auth_never_start(self):
        result, page, _ = run(FakeProbe([state("claimable")]), cooldown=True)
        self.assertEqual(result["status"], "cooldown")
        self.assertEqual(page.prepare_calls, 0)
        page = FakePage([])
        result = W.DailyClaimWorker(FakeProbe([W.ClaimPreparationError("登录失效", kind="auth_required")]),
                                    browser=page).run()
        self.assertEqual(result["status"], "auth_required")

    def test_unavailable_without_browser(self):
        result = W.DailyClaimWorker(FakeProbe([state("claimable")])).run()
        self.assertEqual(result["status"], "unavailable")

    def test_async_lock(self):
        probe = FakeProbe([state("claimable")])
        worker = W.DailyClaimWorker(probe, browser=FakePage([]))
        entered = threading.Event()
        release = threading.Event()
        original = worker._claim_with_retries

        def paused(session):
            entered.set()
            release.wait(2)
            return original(session)

        worker._claim_with_retries = paused
        self.assertTrue(worker.run_async())
        self.assertTrue(entered.wait(1))
        self.assertFalse(worker.run_async())
        release.set()
        worker.join(2)
        self.assertFalse(worker._thread.is_alive())

    def test_error_codes_do_not_turn_into_success(self):
        for code, expected in [(1000202, "unavailable"), (1000206, "failed")]:
            result, _, _ = run(FakeProbe([state("claimable")]), [{"code": code}])
            self.assertEqual(result["status"], expected)
            self.assertFalse(result["ok"])

    def test_service_uses_injected_factories_and_uid_lock(self):
        from wb_raccoon_claim_service import ClaimService
        service = ClaimService(lambda uid: FakeProbe([state("claimed")]),
                               lambda uid: FakePage([]))
        result = service.run("synthetic-account")
        self.assertEqual(result["status"], "already_claimed")
        self.assertEqual(result["uid"], "synthetic-account")
        self.assertEqual(service.running(), [])
        self.assertEqual(service.run("")["status"], "failed")

    def test_no_real_account_or_scheduler_wiring(self):
        import wb_raccoon_claim_worker as worker_module
        self.assertFalse(hasattr(worker_module, "load_auths"))
        with open(os.path.join(ROOT, "backend", "wb_raccoon_claim_browser.py"), encoding="utf8") as handle:
            source = handle.read()
        self.assertNotIn("accounts_dir", source)
        self.assertNotIn("AutomationControlled", source)
        self.assertNotIn("webdriver", source)
        self.assertNotIn("_drag_slider", source)
        self.assertNotIn("slider", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)

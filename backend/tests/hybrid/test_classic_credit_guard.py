"""Classic admission with simulated balances, private settings and mock transports."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_accounts
import wb_classic_chat
import wb_classic_media
import wb_media_client
import wb_credit_cost
import wb_go_outbound
import wb_media_tasks
import wb_settings


class ClassicCreditGuard(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {
            "ACCOUNTS_DIR": self.root, "WB_PROXY_USAGE_DIR": self.root,
            "WB_PROXY_CATALOG_REMOTE": "off", "WB_USAGE_WARMUP": "0"}))
        import wb_proxy as app
        self.app = app
        self.pool = wb_accounts.AccountPool(self.root)
        self.account = self.add("mock-one", 10)
        self.send = Mock(side_effect=lambda *a, **kw: SimpleNamespace(close=Mock()))
        stack.enter_context(patch.object(wb_go_outbound, "urlopen", self.send))
        stack.enter_context(patch.multiple(
            app, ACCOUNTS_DIR=self.root, USAGE_DIR=self.root, POOL=self.pool,
            TEXTS=None, MEDIAS=None, log=Mock(), apply_daily_guards=Mock(),
            free_models_by_realm=Mock(return_value={"cn": {"free"}})))
        self.estimate = stack.enter_context(patch.object(wb_credit_cost, "estimate", return_value=0))
        stack.enter_context(patch.object(wb_accounts, "_guard_warning_after", 0))

    def add(self, uid, remain):
        account = wb_accounts.Account(dict(
            uid=uid, accessToken="fixture", realm="cn", expiresAt=time.time() + 86400,
            credits=dict(remain=remain, updated_at=time.time())), os.path.join(self.root, uid + ".json"))
        self.pool.accounts.append(account)
        return account

    def configure(self, **values):
        rule = dict(new_session=0, precheck=False, fallback=0, stale_hours=0)
        rule.update(values)
        wb_settings.set_credit_guard(self.root, {"global": rule, "cn": None, "intl": None})

    def open(self, session="new", model="paid", **kwargs):
        response, account, _ = self.app.open_upstream(
            {"model": model, "messages": [{"role": "user", "content": "fixture"}]},
            session_key=session, target_realm="cn", **kwargs)
        self.addCleanup(response.close)
        return response, account

    def state(self, state, held=0):
        public = self.account.public()
        self.assertEqual((public["creditGuardState"], public["creditHeld"]), (state, held))

    def test_unidentified_chat_cannot_continue_bound_account(self):
        self.configure(new_session=10)
        self.pool.affinity.bind("warm", self.account.uid)
        with patch.object(self.app, "affinity_route", return_value=(None, None)), self.assertRaisesRegex(RuntimeError, "credit_guard"):
            self.open(None)
        self.send.assert_not_called()

    def test_bound_only_and_denials_do_not_bind(self):
        self.configure(new_session=10)
        self.state("existing_only")
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "credit_guard"):
                self.open()
        self.assertEqual(self.pool.affinity.recent("new"), [])
        self.send.assert_not_called()
        self.pool.affinity.bind("warm", self.account.uid)
        self.open("warm")[0].close()
        other = self.add("mock-two", 11)
        self.assertIs(self.open()[1], other)

    def test_precheck_floor_history_and_close(self):
        self.configure(precheck=True, fallback=3)
        self.account.reserve_credits_override = 4
        self.estimate.return_value = 6
        response, _ = self.open()
        self.state("blocked", 6)
        self.assertEqual(self.estimate.call_args.args[:3], (self.root, "cn", "paid"))
        with self.assertRaisesRegex(RuntimeError, "credit_guard"):
            self.open("second")
        response.close()
        response.close()
        self.state("normal")
        self.estimate.return_value = 6.01
        with self.assertRaises(self.app.PinnedAccountError):
            self.open(pin_account=self.account)
        self.assertEqual(self.send.call_count, 1)

    def test_atomic_holds_and_real_spend(self):
        self.configure(precheck=True, fallback=5)
        guards = [wb_accounts.CreditGuard(self.app, "cn") for _ in range(12)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(lambda g: g.admit(self.account, "paid", {}), guards)), 2)
        self.state("blocked", 10)
        self.account.consume_credit(2)
        for guard in guards:
            guard.release()
        self.state("normal")
        self.assertEqual(self.account.credits["remain"], 8)

    def test_stale_and_free(self):
        self.configure(stale_hours=1, new_session=10, precheck=True, fallback=5)
        now = time.time()
        for credits in (None, {}, {"remain": 10}, {"updated_at": now},
                        {"remain": 10, "updated_at": now + 7200},
                        {"remain": 10, "updated_at": now - 7200, "updated": now}):
            self.account.credits = credits
            self.state("stale")
            with self.assertRaisesRegex(RuntimeError, "credit_guard"):
                self.open()
        self.send.assert_not_called()
        self.open(model="free")[0].close()
        self.state("stale")
        self.account.credits = {"remain": 10, "updated": now}
        self.state("existing_only")
        self.account.credits.update(updated_at=now, updated=0)
        self.state("existing_only")

    def test_regional_override_and_concurrent_session_threshold(self):
        self.configure(new_session=4, precheck=True, fallback=6)
        response, _ = self.open("first")
        self.state("blocked", 6)
        self.assertEqual(self.pool.list_public("cn")[0]["creditHeld"], 6)
        with self.assertRaisesRegex(RuntimeError, "credit_guard"):
            self.open("second")
        response.close()
        self.configure(new_session=7, precheck=True, fallback=3)
        first, _ = self.open("first")
        self.state("existing_only", 3)
        with self.assertRaisesRegex(RuntimeError, "credit_guard"):
            self.open("second")
        self.open("first")[0].close()
        first.close()
        self.state("normal")
        wb_settings.set_credit_guard(self.root, {
            "global": dict(new_session=100, precheck=True, fallback=100, stale_hours=1),
            "cn": dict(new_session=0, precheck=False, fallback=0, stale_hours=0)})
        self.open("second")[0].close()
        self.state("normal")

    def test_disabled_and_missing_estimate(self):
        self.account.credits = None
        self.open()[0].close()
        self.estimate.assert_not_called()
        self.configure(precheck=True)
        for _ in range(2):
            self.open()[0].close()
        warnings = [c for c in self.app.log.call_args_list if "Credit guard:" in str(c)]
        self.assertEqual(len(warnings), 1)
        self.state("normal")

    def test_nonstream_keeps_hold_through_accounting(self):
        self.configure(precheck=True, fallback=6)
        response, account = self.open()
        handler = SimpleNamespace(_key_id=lambda: "", _json=Mock())
        observed = []
        consume = account.consume_credit

        def settle(amount):
            observed.append(account.public()["creditHeld"])
            consume(amount)

        with patch.object(account, "consume_credit", side_effect=settle), \
                patch.object(self.app, "aggregate_stream", return_value={"usage": {"credit": 4}}), \
                patch.object(self.app, "client_facing_model", return_value="paid"), \
                patch.object(self.app, "_persist_usage", return_value=True):
            wb_classic_chat.ChatRoutes._chat_nonstream_response(
                handler, response, "paid", {}, account, time.time(), realm="cn")
        self.assertEqual(observed, [6])
        self.assertEqual(account.credits["remain"], 6)
        self.state("normal")

    def test_queued_video_estimates_at_submit_and_releases_after_callback(self):
        self.configure(precheck=True, fallback=2, new_session=100)
        observed = []

        def settle(task):
            observed.append(self.account.public()["creditHeld"])
            self.account.consume_credit(task["credit"])

        store = wb_media_tasks.MediaTaskStore(out_dir=self.root, autostart=False,
                                              on_finish=settle, resolve_account=lambda uid: self.account)
        store.set_submitter(wb_classic_media.submit_queued_video_task)
        task = store.create_pending("video", {"seconds": 5, "enable_audio": False},
                                    {"prompt": "fixture", "reference_images": ["fixture"]})
        self.state("existing_only")
        with patch.object(self.app, "media_tasks", return_value=store), \
                patch.object(self.app, "_pick_media_account_for", return_value=self.account), \
                patch.object(self.app, "media_cost_hint", return_value=8) as price, \
                patch.object(wb_media_client, "submit_video", return_value={"taskId": "mock-task"}):
            store._pump()
        price.assert_called_once_with("video", 5, None, with_reference=True, audio=False)
        self.state("existing_only", 8)
        store._finish(task["id"], "completed", credit=7)
        self.assertEqual(observed, [8])
        self.assertEqual(self.account.credits["remain"], 3)
        self.state("existing_only")
        self.estimate.assert_not_called()

    def test_unexpected_error_releases(self):
        self.configure(precheck=True, fallback=5)
        self.send.side_effect = RuntimeError("mock transport failed")
        with self.assertRaisesRegex(RuntimeError, "mock transport failed"):
            self.open()
        self.send.assert_called()
        self.state("normal")

    def test_media_holds_hint_until_terminal_or_cancel(self):
        self.configure(precheck=True, fallback=2, new_session=50)
        guard = wb_accounts.CreditGuard(self.app, "cn")
        store = wb_media_tasks.MediaTaskStore(out_dir=self.root, autostart=False,
                                              resolve_account=lambda uid: self.account)
        for cancel in (True, False):
            picked = wb_classic_media.guarded_media_pick(
                guard, lambda _: self.account, set(), "video", {}, 7)
            self.assertIs(picked, self.account)
            task = store.create("video", {}, picked.uid, {}, "mock-task", release_credit=guard.release)
            self.state("existing_only", 7)
            second = wb_accounts.CreditGuard(self.app, "cn")
            self.assertFalse(second.admit(picked, "image", {}, cost_hint=4))
            if cancel:
                self.assertTrue(store.cancel(task["id"]))
            else:
                store._finish(task["id"], "failed")
            self.state("existing_only")
        self.estimate.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""#95 / #102: autonomous Go, disposable CN accounts and loopback upstream only.

Set WB_GATEWAY_BIN to a separately built executable. No build or installation
is performed here. TEMP/TMP (or TMPDIR) control the harness scratch directory.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import test_autonomous as auto
    from .test_provider_compat import IMAGE, media_server
else:
    import test_autonomous as auto
    from test_provider_compat import IMAGE, media_server


FIRST, SECOND = "mock-cn-acct-1", "mock-cn-acct-2"
FREE = "hy4-preview-f"
OTHER_PAID = "hy4-preview"
DENIED = (402, 403, 429, 503)


def rule(new_session=0, precheck=False, fallback=0, stale_hours=0):
    return dict(new_session=new_session, precheck=precheck,
                fallback=fallback, stale_hours=stale_hours)


def balance(remain, age=0):
    return dict(remain=remain, updated_at=time.time() - age * 3600)


class CreditProtection(unittest.TestCase):
    exchange = auto.Autonomous.exchange
    health = auto.Autonomous.health
    rows = auto.Autonomous.rows
    settled = auto.Autonomous.settled

    def setUp(self):
        binary = os.environ.get("WB_GATEWAY_BIN") or auto.gateway_binary_path()
        self.binary = str(Path(binary).resolve(strict=True))
        auto.Autonomous.setUp(self)
        self.config["account_max_concurrent"] = 4
        self.config["credit_guard"] = {"global": rule(), "intl": None, "cn": None}
        self.guard = self.config["credit_guard"]
        self.templates = {}
        for uid in (FIRST, SECOND):
            path = self.accounts / (uid + ".json")
            data = json.loads(path.read_bytes())
            self.assertEqual((data["uid"], data["realm"]), (uid, "cn"))
            data.pop("refreshToken", None)
            self.templates[uid] = data
            path.unlink()

    def account(self, credits, uid=FIRST, **fields):
        data = dict(self.templates[uid], **fields)
        if credits is None:
            data.pop("credits", None)
        else:
            data["credits"] = credits
        auto.replace_json(self.accounts / (uid + ".json"), data)

    @contextmanager
    def running(self, credit=1):
        auto.replace_json(self.settings, self.config)
        usage = dict(prompt_tokens=40, completion_tokens=5, total_tokens=45, credit=credit)
        with patch.object(auto, "gateway_binary_path", return_value=self.binary), \
                patch.object(auto.mock_upstream, "_deterministic_usage", return_value=usage), \
                auto.Autonomous.gateway(self):
            yield

    def send(self, session, **options):
        headers = dict(auto.AUTH)
        if session is not None:
            headers["X-Session-ID"] = session
        return self.exchange(dict(auto.CHAT, **options), headers)

    def accepted(self, session, uid=FIRST, **options):
        before = self.up.state.snapshot()["total_calls"]
        code, _, raw = self.send(session, **options)
        self.assertEqual(code, 200, raw)
        reply = json.loads(raw)
        self.assertEqual(reply["choices"][0]["message"]["content"], "tail-ok")
        self.settled(before, False, reply["usage"]["total_tokens"], uid)

    def rejected(self, session, **options):
        before = self.up.state.snapshot()["total_calls"]
        rows = self.rows()
        code, _, raw = self.send(session, **options)
        self.assertIn(code, DENIED, raw)
        self.assertEqual(self.up.state.snapshot()["total_calls"], before)
        self.assertEqual(self.rows(), rows)

    def test_absent_and_disabled_keep_unknown_balance_eligible(self):
        self.account(None)
        del self.config["credit_guard"]
        with self.running():
            self.accepted("legacy")
        self.config["credit_guard"] = self.guard
        with self.running():
            self.accepted("defaults")

    def test_inherited_threshold_inclusive_and_cn_complete_override(self):
        self.account(balance(10))
        self.guard["global"] = rule(new_session=10)
        with self.running():
            self.rejected("null-inherits")
        del self.guard["cn"]
        with self.running():
            self.rejected("missing-inherits")
        self.guard["cn"] = rule()
        with self.running():
            self.accepted("local-zero")

    def test_sticky_spend_crosses_threshold_then_account_floor(self):
        # 11 -> 10 closes new sessions; the bound session can spend down
        # to its own floor of 8, even though the global reserve is 9.
        self.account(balance(11), reserveCreditsOverride=8)
        self.config["reserve_credits"] = 9
        self.guard["global"] = rule(new_session=10)
        with self.running():
            self.accepted("bound")
            self.rejected("new")
            self.accepted("bound")
            self.accepted("bound")
            self.rejected("bound")
            self.assertEqual(sum(row["credit"] for row in self.rows()), 3)

    def test_conversation_id_binding(self):
        self.account(balance(11))
        self.guard["cn"] = rule(new_session=10)
        with self.running():
            self.accepted(None, conversation_id="one")
            self.rejected(None, conversation_id="two")
            self.accepted(None, conversation_id="one")

    def test_precheck_exact_fit_and_override(self):
        self.guard["global"] = rule(precheck=True, fallback=5)
        self.config["reserve_credits"] = 1
        self.account(balance(8), reserveCreditsOverride=3)
        with self.running():
            self.accepted("exact")
            # Use an unsampled model so only the fallback sets the price.
            self.rejected("exact", model=OTHER_PAID)

    def test_precheck_reroutes_preferred_account(self):
        # Establish the preferred account with a cheap request, then its
        # remaining balance after reserve is 4, below the minimum of 5.
        self.config["reserve_credits"] = 2
        self.account(balance(7), priority=10)
        self.account(balance(1000), SECOND, priority=1)
        self.guard["global"] = rule(precheck=True, fallback=5)
        with self.running():
            self.accepted("same")
            self.accepted("same", SECOND, model=OTHER_PAID)
            self.assertEqual([row["account"] for row in self.rows()], [FIRST, SECOND])

    def test_missing_estimate_then_actual_model_credit_history(self):
        self.guard["global"] = rule(precheck=True)
        self.account(balance(101))
        with self.running(credit=100):
            # No history and no fallback: allow the first paid dispatch.
            self.accepted("seed")
            self.assertEqual(self.rows()[0]["credit"], 100)
        # Restart with a cold rate cache and the same SQLite journal.
        with self.running(credit=0):
            # One credit left; no rate from the seed should leak to other models.
            self.accepted("unrelated", model=OTHER_PAID)
            self.rejected("large", max_tokens=4096,
                          messages=[{"role": "user", "content": "token " * 512}])

    def test_no_estimate_warns_once_without_blocking(self):
        self.guard["global"] = rule(precheck=True)
        self.account(balance(10))
        with self.running(credit=0):
            self.accepted("first")
            self.accepted("second")
        log = (self.root / "gateway.log").read_text(encoding="utf8")
        self.assertEqual(log.count("Credit guard: no paid model sample"), 1)

    def test_stale_unknown_and_timestamp_precedence(self):
        self.guard["global"] = rule(stale_hours=1)
        for label, credits in (
                ("unknown", None), ("missing-time", {"remain": 50}),
                ("missing-balance", {"updated_at": time.time()}),
                ("expired", balance(50, age=2)),
                ("expired-primary", dict(balance(50, age=2), updated=time.time()))):
            with self.subTest(label=label):
                self.account(credits)
                with self.running():
                    self.rejected(label)
        self.account(dict(balance(50), updated=time.time() - 7200))
        with self.running():
            self.accepted("fresh-primary")
        self.account(dict(remain=50, updated=time.time()))
        with self.running():
            self.accepted("legacy-timestamp")

    def test_known_free_cn_model_bypasses_paid_guards(self):
        self.guard["global"] = rule(new_session=100, precheck=True, fallback=100, stale_hours=1)
        self.account(balance(1, age=2))
        with self.running(credit=0):
            self.rejected("paid")
            self.accepted("free", model=FREE)
            self.assertEqual(self.rows()[0]["credit"], 0)

    def concurrent_reroute(self, remain, threshold):
        # More than one slot per account. Only the credit hold should steer
        # request two away from the preferred account, before any settlement.
        self.account(balance(remain), priority=10)
        self.account(balance(100), SECOND, priority=1)
        self.guard["cn"] = rule(new_session=threshold, precheck=True, fallback=5)
        entered, release = threading.Event(), threading.Event()
        dispatch = self.up._dispatch_chat
        arrivals = []

        async def pause_first(reader, writer, body, headers, mode, params, rec):
            arrivals.append(rec.account)
            if len(arrivals) == 1:
                entered.set()
                while not release.is_set():
                    await asyncio.sleep(.01)
            await dispatch(reader, writer, body, headers, mode, params, rec)

        with patch.object(self.up, "_dispatch_chat", pause_first), self.running(credit=0), \
                ThreadPoolExecutor(max_workers=1) as workers:
            first = workers.submit(self.send, "held")
            try:
                self.assertTrue(entered.wait(4), "first request did not reach the mock")
                code, _, raw = self.send("competing")
                self.assertEqual(code, 200, raw)
                self.assertEqual(arrivals, [FIRST, SECOND])
                self.assertFalse(first.done())
            finally:
                release.set()
            code, _, raw = first.result(timeout=8)
            self.assertEqual(code, 200, raw)
            self.assertCountEqual([row["account"] for row in self.rows()], [FIRST, SECOND])
            # Neither request actually spent the estimate. The preferred
            # account must be eligible again after the hold is released.
            self.accepted("after-release")

    def test_concurrent_estimate_is_reserved_and_released(self):
        self.concurrent_reroute(remain=9, threshold=0)

    def test_new_session_threshold_counts_inflight_estimate(self):
        # Another estimate would fit, but 15 - 5 == the new-session floor.
        self.concurrent_reroute(remain=15, threshold=10)

    def test_sessionless_image_ignores_only_new_session_threshold(self):
        self.account(balance(50))
        self.guard["cn"] = rule(new_session=100)
        catalog = self.root / "catalog"
        catalog.mkdir(exist_ok=True)
        auto.replace_json(catalog / "product-config-cn.json",
                          {"models": [{"id": IMAGE, "tags": ["text-to-image"]}]})
        body = dict(model=IMAGE, prompt="fixture", response_format="b64_json")
        with media_server() as server:
            upstream = SimpleNamespace(base_url=f"http://{auto.HOST}:{server.server_port}")
            with patch.object(self, "up", upstream), self.running():
                code, _, raw = self.exchange(body, path="/v1/images/generations")
                self.assertEqual(code, 200, raw)
                self.assertTrue(json.loads(raw)["data"][0]["b64_json"])
                self.assertEqual([path for path, _ in server.calls], ["/v2/images/generations"])
                self.assertEqual([row["account"] for row in self.rows()], [FIRST])


if __name__ == "__main__":
    unittest.main()

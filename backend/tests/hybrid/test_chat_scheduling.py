"""Panel scheduling through both local gateways. Only the synthetic upstream waits."""
import json
from pathlib import Path
import time
import unittest

if __package__:
    from .test_compatibility import request, sandbox
    from .test_deep_engine import DEEP
    from .test_native_policy import NATIVE, UID, call, held_request, key_entry
else:
    from test_compatibility import request, sandbox
    from test_deep_engine import DEEP
    from test_native_policy import NATIVE, UID, call, held_request, key_entry


def policy(mode, limit, wait, account):
    return dict(mode=mode, limit=limit, wait_seconds=wait, account_limit=account)


def isolated(engine, *, limit=7, wait=0.625, settings=None):
    options = dict(DEEP) if engine == "go" else {}
    options["overrides"] = dict(options.get("overrides", {}),
                                WB_MAX_CONCURRENT_CHAT=str(limit), WB_CHAT_SLOT_WAIT=str(wait))
    return sandbox(engine, settings=settings, **options)


class ChatScheduling(unittest.TestCase):
    def login(self, gw):
        self.gw = gw
        self.headers = {"X-Panel-Token": gw._panel_login(), "Origin": gw.base_url}
        if gw.env["WB_GATEWAY_ENGINE"] == "go":
            runtime = gw.hybrid_status()
            self.assertTrue(runtime["independent"])
            self.generation = runtime["generation"]

    def panel(self, path, body=None, expected=200):
        code, reply = request(self.gw, path, body, self.headers)
        self.assertEqual(code, expected, (path, code, reply.get("error")))
        return reply

    def check_config(self, expected):
        data = self.panel("/settings")
        self.assertEqual(data["chat_concurrency"], expected)
        self.assertEqual(data["account_max_concurrent"], expected["account_limit"])

    def live(self, limit, capacity, active=0, queued=0, waiting=None):
        # Go publishes live counters asynchronously. Never infer queueing
        # from how long a request took, or release the holder before observing it.
        expected = dict(active_chats=active, queued_chats=queued, chat_limit=limit,
                        ready_accounts=2, account_capacity=capacity)
        deadline = time.monotonic() + 4
        while True:
            data = self.panel("/usage/live")
            actual = {field: data[field] for field in expected}
            if actual == expected:
                for name, value in actual.items():
                    if value is not None:
                        self.assertIs(type(value), int, name)
                return
            if waiting is not None and waiting.done():
                self.fail(f"contender returned before queue observation: {waiting.result()}, {actual}")
            if time.monotonic() >= deadline:
                self.assertEqual(actual, expected)
            time.sleep(0.1)

    def save(self, submitted, effective=None):
        expected = effective or submitted
        reply = self.panel("/settings/save", {"chat_concurrency": submitted})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["chat_concurrency"], expected)
        self.check_config(expected)
        self.live(expected["limit"], expected["account_limit"] * 2 or None)

    def test_modes_hot_update_and_restart(self):
        for engine in ("python", "go"):
            with self.subTest(engine=engine), isolated(engine) as (gw, up):
                fixed = policy("fixed", 4096, 3600, 10)
                with gw:
                    self.login(gw)
                    self.check_config(policy("inherit", 7, 0.625, 0))
                    self.live(7, None)
                    self.save(policy("auto", 11, 0.375, 2), policy("auto", 32, 0.375, 2))
                    self.save(fixed)
                    if engine == "go":
                        self.assertEqual(gw.hybrid_status()["generation"], self.generation)

                # Restart with the same settings and ledger but new process defaults.
                gw.env.update(WB_MAX_CONCURRENT_CHAT="5", WB_CHAT_SLOT_WAIT="1.25")
                with gw:
                    self.login(gw)
                    self.check_config(fixed)
                    self.live(4096, 20)
                    self.save(policy("inherit", 99, 22, 3), policy("inherit", 5, 1.25, 3))
                    self.save(policy("fixed", 1, 0, 0))
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_invalid_save_is_atomic(self):
        saved = policy("fixed", 4, 1.125, 2)
        other = policy("fixed", 9, 3.5, 8)
        invalid = [None, [], {}, dict(other, mode="dynamic"), dict(other, extra=1)]
        for field, values in (
                ("limit", [0, 4097, 1.5, True, "4"]),
                ("wait_seconds", [-0.1, 3600.01, False, "2"]),
                ("account_limit", [-1, 11, 0.5, True, None])):
            invalid.extend(dict(other, **{field: value}) for value in values)
        for engine in ("python", "go"):
            with self.subTest(engine=engine), isolated(engine) as (gw, up), gw:
                self.login(gw)
                self.save(saved)
                path = Path(gw.acc_dir, "settings.json")

                def persisted():
                    raw = json.loads(path.read_text(encoding="utf-8-sig"))
                    return {k: raw.get(k) for k in ("chat_concurrency", "account_max_concurrent", "ui_language")}

                before = persisted()
                cases = [dict(chat_concurrency=value) for value in invalid]
                cases.append(dict(chat_concurrency=dict(other, limit=0), ui_language="en"))
                for payload in cases:
                    with self.subTest(payload=payload):
                        error = self.panel("/settings/save", payload, expected=400)
                        self.assertIn("error", error)
                        self.assertEqual(persisted(), before)
                self.check_config(saved)
                self.live(4, 4)
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_live_queue_release_and_account_limit(self):
        # A single eligible UID makes an account cap observable independently
        # of the global limit. The panel reports capacity across both accounts.
        settings = dict(api_keys=[key_entry(enabled=True, accounts=[UID])])
        for engine in ("python", "go"):
            with self.subTest(engine=engine), isolated(engine, limit=2, wait=0, settings=settings) as (gw, up), gw:
                self.login(gw)
                self.save(policy("fixed", 1, 7.25, 0))
                with held_request(gw, up, NATIVE) as (pool, starts, release):
                    self.live(1, None, active=1)
                    second = pool.submit(call, gw, NATIVE)
                    self.live(1, None, active=1, queued=1, waiting=second)
                    self.assertFalse(second.done())
                    self.assertEqual(starts, [UID])
                    release.set()
                    code, reply = second.result(timeout=6)
                    self.assertEqual(code, 200, reply)
                self.assertEqual(starts, [UID, UID])
                self.live(1, None)

                # Inherit restores both environment controls, but the panel's
                # account cap must still apply even with a free global slot.
                self.save(policy("inherit", 9, 20, 1), policy("inherit", 2, 0, 1))
                with held_request(gw, up, NATIVE) as (_, starts, _):
                    self.live(2, 2, active=1)
                    code, reply = call(gw, NATIVE)
                    self.assertEqual(code, 429, reply)
                    self.assertEqual(starts, [UID])
                    self.live(2, 2, active=1)
                self.live(2, 2)
                self.assertEqual(up.state.snapshot()["total_calls"], 3)
                if engine == "go":
                    runtime = gw.hybrid_status()
                    self.assertEqual(runtime["generation"], self.generation)
                    self.assertEqual(runtime["ipc_calls"], 0)
                    self.assertEqual(runtime["deep_settled"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)

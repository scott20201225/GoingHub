"""Opt-in M2 fault integration. Run python tests/hybrid/faults.py -v.

Only a synthetic CN upstream is allowed. The child-local shim wraps the real
control RPC to inject faults and record decisions without credentials or bodies.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import sqlite3
import time
import unittest

if __package__:
    from .test_compatibility import AUTH, CHAT, KEY, MODEL, events, request, sandbox
    from .test_lifecycle import owned_child, psutil
else:
    from test_compatibility import AUTH, CHAT, KEY, MODEL, events, request, sandbox
    from test_lifecycle import owned_child, psutil

PATH = "/v1/chat/completions"
LIMIT = {"id": "k_test_1", "enabled": True, "key": KEY, "realm": "cn", "concurrency_limit": 1}

# Installed only via the temporary launcher's PYTHONPATH. Fail closed if a
# retry changes destination. Never expose an IPC token or a test HTTP endpoint.
_SHIM = """
import os
import threading
import wb_gateway_native as native
from pathlib import Path
trace = Path(__file__).with_name('rpc.trace')
fault = os.environ['TEST_FAULT']
original = native.Native.rpc
if fault in ('renew', 'expire', 'write_failure'):
    native.TTL = 3

# prepare and cancel complete on separate RPC threads. On Windows two
# append handles can write at the same offset. Include close/flush in the
# lock, but never hold it over the RPC itself (cancel must unblock prepare).
trace_lock = threading.Lock()

def note(text):
    with trace_lock, trace.open('a', encoding='utf8') as out:
        print(text, file=out)

def observed(self, op, msg):
    note('start ' + op)
    if fault == 'expire' and op == 'renew':
        return 409, {'ok': False}
    code, result = original(self, op, msg)
    if result.get('decision') == 'native':
        plan = result['upstream']
        if plan['url'] != os.environ['WB_CN_CHAT_UPSTREAM'] + '/v2/chat/completions' or plan.get('proxy'):
            raise RuntimeError('unsafe synthetic destination')
        if fault == 'timeout':
            plan['idle_timeout_ms'] = plan['body_timeout_ms'] = 350
        if fault == 'replay' and op == 'prepare':
            _, duplicate = original(self, op, msg)
            same = all(duplicate.get(k) == result[k] for k in ('lease_id', 'attempt_id'))
            note('duplicate ' + duplicate['decision'] + ' ' + str(same))
            _, changed = original(self, op, dict(msg, body=dict(msg['body'], stream=True)))
            note('changed ' + str(changed.get('status')))
        if fault == 'pre_send' and not trace.with_suffix('.sent').exists():
            trace.with_suffix('.sent').touch()
            note('drop prepare')
            return 503, {}
    note(op + ' ' + str(result.get('status', result.get('decision', code))))
    if fault == 'replay' and op == 'finish' and result.get('status') == 'committed':
        conflict, _ = original(self, op, dict(msg, elapsed_ms=msg['elapsed_ms'] + 1))
        note('conflict ' + str(conflict))
        return 503, {}  # Commit succeeded, Go gets no usable ACK.
    return code, result

native.Native.rpc = observed
note('ready')
"""


def prompt(mode, stream=True):
    return {"model": MODEL, "stream": stream,
            "messages": [{"role": "user", "content": "[mock:" + mode + "] fault"}]}


def wait_for(check, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check() and time.monotonic() <= deadline:
            return
        time.sleep(.02)
    raise AssertionError(f"condition not met in {timeout}s")


@contextmanager
def active_stream(gw):
    with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=6)) as conn:
        conn.request("POST", PATH, json.dumps(prompt("long:duration_ms=12000,heartbeat_ms=100")),
                     {"Content-Type": "application/json", **AUTH})
        with conn.getresponse() as res:
            if res.status != 200:
                raise AssertionError(f"stream returned HTTP {res.status}")
            for line in res:
                if b"long-stream-start-" in line:
                    yield
                    return
            raise AssertionError("stream ended before first content")


class NativeFaults(unittest.TestCase):
    @contextmanager
    def instance(self, fault="", keys=None, wait=3):
        with sandbox("go", native=["chat"], settings={"api_keys": keys or [LIMIT]},
                     overrides={"WB_CHAT_SLOT_WAIT": str(wait), "TEST_FAULT": fault}) as (gw, up):
            root = Path(gw.acc_dir).parent
            gw.env["PYTHONPATH"] = os.pathsep.join((str(root), gw.repo_dir))
            with (root / "sitecustomize.py").open("a", encoding="utf8") as f:
                f.write(_SHIM)
            self.trace = root / "rpc.trace"
            self.gw, self.up = gw, up
            with gw:
                self.assertIn("ready", self.log())
                state = gw.hybrid_status()
                self.assertEqual(state["native_routes"], ["chat"])
                self.generation = state["generation"]
                yield gw

    def log(self):
        return self.trace.read_text("utf8").splitlines()

    def calls(self):
        return self.up.state.snapshot()["calls"]

    def settled(self, native, rejected=0, unknown=0, recovered=0, pre_send=0):
        state = self.gw.hybrid_status()
        self.assertEqual(state["generation"], self.generation)
        self.assertEqual(state["hits"]["native"]["chat"], native)
        self.assertEqual(state["hits"]["rejected"]["chat"], rejected)
        self.assertEqual(state["inflight"], 0)
        self.assertEqual(state["pending_settlements"], 0)
        self.assertEqual(state["unresolved"], unknown)
        self.assertEqual(state["blocked"], bool(unknown))
        with closing(sqlite3.connect(Path(self.gw.usage_dir) / "ledger.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM extra WHERE name='hybrid_intent'").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT count(*) FROM extra WHERE name='hybrid_unresolved'").fetchone(),
                             (unknown,))
            rows = [json.loads(raw) for raw, in db.execute("SELECT raw FROM events ORDER BY id")]
        ids = [r["request_id"] for r in rows if r.get("gateway_event_id")]
        self.assertEqual(len(ids), native + pre_send - (unknown - recovered))
        self.assertEqual(len(set(ids)), len(ids))
        for row in rows:
            if row.get("gateway_event_id"):
                self.assertEqual(row["gateway_event_id"], row["request_id"] + ":0")
        return rows

    def test_retry_before_content(self):
        with self.instance() as gw:
            for status in (429, 500):
                self.assertEqual(request(gw, PATH, prompt(f"fail_{status}_once"), AUTH)[0], 200)
                first, second = self.calls()[-2:]
                self.assertEqual((first["status"], second["status"]), (status, 200))
                self.assertNotEqual(first["account"], second["account"])
            self.assertEqual(len(self.calls()), 4)
            rows = self.settled(2)
            self.assertEqual(len(rows), 2)
            for row, call in zip(rows, self.calls()[1::2]):
                self.assertTrue(row["auto_retry"])
                self.assertEqual(row["outcome"], "completed")
                self.assertEqual(row["total_tokens"], call["total_tokens"])
                self.assertAlmostEqual(row["credit"], call["credit"])

    def test_lost_ack_and_conflict(self):
        with self.instance("replay") as gw:
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(len(self.settled(1)), 1)
            self.assertIn("duplicate native True", self.log())
            self.assertIn("changed 409", self.log())
            self.assertIn("conflict 409", self.log())
            self.assertEqual([x for x in self.log() if x.startswith("finish ")],
                             ["finish committed", "finish already_committed"])

    def test_renewal_beyond_initial_ttl(self):
        with self.instance("renew") as gw:
            code, frames = request(gw, PATH, prompt("long:duration_ms=4300,heartbeat_ms=100"), AUTH)
            self.assertEqual(code, 200)
            self.assertIn("long-stream-end", json.dumps(frames))
            self.assertGreaterEqual(self.log().count("renew 200"), 3)
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(self.settled(1)[0]["outcome"], "completed")

    def test_disconnect_and_shared_key_limit(self):
        with self.instance(wait=.25) as gw:
            with active_stream(gw):
                self.assertEqual(request(gw, "/chat/completions", CHAT, AUTH)[0], 429)
                self.assertEqual(gw.hybrid_status()["pending_settlements"], 1)
            wait_for(lambda: self.calls() and self.calls()[0]["cancelled"] and "finish committed" in self.log()
                     and not gw.hybrid_status()["inflight"])
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(len(self.calls()), 2)
            rows = self.settled(2)
            self.assertEqual([r["outcome"] for r in rows if r.get("gateway_event_id")],
                             ["client_aborted", "completed"])

    def test_unknown_usage_blocks_replay(self):
        for fault, mode in (("expire", "long:duration_ms=6000,heartbeat_ms=100"),
                            ("timeout", "body_hang_once:seconds=2"),
                            ("", "sse_error:after_text=1"), ("", "mid_abort")):
            with self.subTest(mode=mode), self.instance(fault) as gw:
                code, body = request(gw, PATH, prompt(mode), AUTH)
                if code == 200:
                    self.assertIn("error", body[-1])
                else:
                    self.assertEqual(code, 503)
                self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
                wait_for(lambda: self.calls(), timeout=3)
                self.assertEqual(len(self.calls()), 1)
                self.assertEqual(self.settled(1, rejected=1, unknown=1), [])
                if fault == "expire":
                    self.assertIn("start renew", self.log())
                    wait_for(lambda: self.calls()[0]["cancelled"])
                elif not fault:
                    self.assertTrue(self.calls()[0]["emitted_content"])


    def test_pre_send_cancel(self):
        with self.instance("pre_send") as gw:
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
            self.assertIn("drop prepare", self.log())
            self.assertIn("cancel 200", self.log())
            self.assertEqual(self.calls(), [])
            row, = self.settled(0, rejected=1, pre_send=1)
            self.assertEqual(row["outcome"], "client_aborted")
            self.assertEqual(row["status"], 499)
            self.assertEqual(events(gw)[0][2:], (0, 0))
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(len(self.settled(1, rejected=1, pre_send=1)), 2)

    def test_queued_disconnect(self):
        with self.instance(wait=6) as gw:
            with active_stream(gw):
                with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=3)) as client:
                    client.request("POST", PATH, json.dumps(CHAT),
                                   {"Content-Type": "application/json", **AUTH})
                    wait_for(lambda: self.log().count("start prepare") == 2)

                def queued_request_released():
                    trace = self.log()
                    return ("cancel 200" in trace and "prepare 429" in trace
                            and gw.hybrid_status()["inflight"] == 1)

                wait_for(queued_request_released)
                self.assertEqual(self.calls(), [])
            wait_for(lambda: self.calls() and "finish committed" in self.log())
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(len(self.calls()), 2)
            self.settled(2, rejected=1)

    def test_key_permissions(self):
        keys = [LIMIT, dict(LIMIT, id="off", key="off-local", enabled=False),
                dict(LIMIT, id="model", key="model-local", models=["other-model"]),
                dict(LIMIT, id="scope", key="scope-local", accounts=["mock-cn-acct-2"])]
        with self.instance(keys=keys) as gw:
            for key, expected in (("invalid", 401), ("off-local", 401), ("model-local", 400)):
                with self.subTest(key=key):
                    code, reply = request(gw, PATH, CHAT, {"X-Api-Key": key})
                    self.assertEqual(code, expected)
                    self.assertIn("error", reply)
            self.assertEqual(self.calls(), [])
            self.assertEqual(request(gw, PATH, CHAT, {"X-Api-Key": "scope-local"})[0], 200)
            self.assertEqual([c["account"] for c in self.calls()], ["mock-cn-acct-2"])
            rows = self.settled(1, rejected=3)
            self.assertEqual(sum(r.get("outcome") == "completed" for r in rows), 1)

    def test_revoke_queued_key(self):
        with self.instance(wait=6) as gw, ThreadPoolExecutor(1) as pool:
            panel = {"X-Panel-Token": gw._panel_login()}
            with active_stream(gw):
                queued = pool.submit(request, gw, PATH, CHAT, AUTH)
                wait_for(lambda: self.log().count("start prepare") == 2)
                self.assertFalse(queued.done())
                change = {"api_keys": [dict(LIMIT, enabled=False)]}
                self.assertEqual(request(gw, "/settings/save", change, panel)[0], 200)
                self.assertFalse(queued.done())
            self.assertIn(queued.result(timeout=8)[0], (401, 403))
            wait_for(lambda: self.calls() and "finish committed" in self.log())
            self.assertEqual(len(self.calls()), 1)
            self.assertTrue(self.calls()[0]["cancelled"])
            self.settled(1, rejected=1)

    def test_sqlite_write_failure(self):
        with self.instance("write_failure") as gw:
            with closing(sqlite3.connect(Path(gw.usage_dir) / "ledger.sqlite3")) as db:
                db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON events
                              BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END""")
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
            self.assertTrue(gw.hybrid_status()["blocked"])
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
            wait_for(lambda: gw.hybrid_status()["unresolved"] == 1, timeout=6)
            self.assertEqual(self.settled(1, rejected=1, unknown=1), [])
            self.assertEqual(len(self.calls()), 1)
            self.assertGreater(self.log().count("start finish"), 0)

    def test_large_post_delegated_with_native_enabled(self):
        with self.instance() as gw:
            body = prompt("short:text=end-marker", False)
            body["messages"][0]["content"] = "x" * (2 * 1024 * 1024) + body["messages"][0]["content"]
            code, reply = request(gw, PATH, body, AUTH)
            self.assertEqual(code, 200)
            self.assertEqual(reply["choices"][0]["message"]["content"], "end-marker")
            self.assertEqual(gw.hybrid_status()["hits"]["delegate"]["chat"], 1)
            self.assertNotIn("start prepare", self.log())
            self.assertEqual(len(self.settled(0)), 1)
            self.assertEqual(len(self.calls()), 1)

    def test_fragmented_sse(self):
        with self.instance() as gw:
            with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=8)) as conn:
                conn.request("POST", PATH, json.dumps(prompt("tools")),
                             {"Content-Type": "application/json", **AUTH})
                with conn.getresponse() as res:
                    self.assertEqual(res.status, 200)
                    frames = [line[5:].strip() for line in res if line.startswith(b"data:")]
            # Frozen chat_stream_tools_utf8_crlf ends with finish, usage, DONE.
            self.assertEqual(frames.count(b"[DONE]"), 1)
            self.assertEqual(frames.pop(), b"[DONE]")
            chunks = [json.loads(frame) for frame in frames]
            finishes = [(i, c["finish_reason"]) for i, chunk in enumerate(chunks)
                        for c in chunk["choices"] if c.get("finish_reason") is not None]
            self.assertEqual(finishes, [(len(chunks) - 2, "tool_calls")])
            self.assertEqual([i for i, c in enumerate(chunks) if "usage" in c], [len(chunks) - 1])
            self.assertEqual(chunks[-1]["choices"], [{"index": 0, "delta": {}, "finish_reason": None}])
            choices = [c for chunk in chunks for c in chunk["choices"]]
            deltas = [c["delta"] for c in choices]
            self.assertEqual("".join(d.get("content") or "" for d in deltas), "你好世界😀 ")
            tools = [t for d in deltas for t in d.get("tool_calls", [])]
            self.assertEqual([t["id"] for t in tools if t.get("id")], ["call_mock_0", "call_mock_1"])
            for i, expected in enumerate(({"city": "上海"}, {"tz": "Asia/Shanghai"})):
                args = "".join(t["function"]["arguments"] for t in tools if t["index"] == i)
                self.assertEqual(json.loads(args), expected)
            row, = self.settled(1)
            call, = self.calls()
            self.assertEqual(chunks[-1]["usage"]["total_tokens"], call["total_tokens"])
            self.assertEqual(row["total_tokens"], call["total_tokens"])
            self.assertAlmostEqual(row["credit"], call["credit"])

    def test_writer_lock_delays_success(self):
        with self.instance() as gw, ThreadPoolExecutor(1) as pool:
            job = pool.submit(request, gw, PATH,
                              prompt("long:duration_ms=1600,heartbeat_ms=100", False), AUTH)
            wait_for(lambda: "prepare native" in self.log())
            with closing(sqlite3.connect(Path(gw.usage_dir) / "ledger.sqlite3")) as db:
                db.execute("BEGIN IMMEDIATE")
                wait_for(lambda: "start finish" in self.log(), timeout=4)
                self.assertFalse(job.done())
                self.assertEqual(events(gw), [])
                db.rollback()
            self.assertEqual(job.result(timeout=6)[0], 200)
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(len(self.settled(1)), 1)

    @unittest.skipUnless(psutil, "psutil needed to verify child ownership")
    def test_crash_during_stream_and_restart(self):
        for target in ("go", "python"):
            with self.subTest(target=target), self.instance() as gw:
                child = owned_child(gw)
                with active_stream(gw):
                    self.assertEqual(gw.hybrid_status()["pending_settlements"], 1)
                    (child if target == "go" else gw.proc).kill()
                    self.assertNotEqual(gw.proc.wait(timeout=10), 0)
                child.wait(timeout=8)
                # An abrupt Windows reset can raise in drain() before the
                # mock's EOF watcher sets cancelled. Require early termination.
                wait_for(lambda: self.calls())
                call, = self.calls()
                self.assertLess(call["finished_at"] - call["started_at"], 10)
                self.assertEqual(call["total_tokens"], 0)
                self.assertEqual(events(gw), [])
                gw.stop()
                gw.start()
                generation = gw.hybrid_status()["generation"]
                self.assertNotEqual(generation, self.generation)
                self.generation = generation
                self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
                self.assertEqual(self.settled(0, rejected=1, unknown=1, recovered=1), [])
                self.assertEqual(len(self.calls()), 1)


if __name__ == "__main__":
    unittest.main()

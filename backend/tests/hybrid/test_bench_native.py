"""Pure M21 checks. No gateway process, listeners, transport or load driver."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import bench_native as b
else:
    import bench_native as b


class IsolationTests(unittest.TestCase):
    def test_opt_in_and_bounds(self):
        for extra in ([], ["--run", "--levels", "501"], ["--run", "--rounds", "0"],
                      ["--run", "--levels", "10", "10"], ["--run", "--url", "http://invalid"],
                      ["--run", "--accounts-dir", "accounts"], ["--run", "--binary", "test"],
                      ["--run", "--stability-seconds", "5", "--rounds", "1"],
                      ["--run", "--stability-seconds", "60", "--levels", "10", "50"],
                      ["--run", "--stability-seconds", "3600", "--stability-rps", "100"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                b.options(extra)

    def test_matrix_and_stability_are_separate(self):
        opts = b.options(["--run", "--rounds", "3"])
        self.assertEqual(opts.rounds, 3)
        self.assertEqual(list(b.cells(opts)), [(n, p) for n in (10, 50, 100, 200, 500)
                                                for p in ("short", "sse")])
        opts = b.options(["--run", "--stability-seconds", "20", "--levels", "50"])
        self.assertEqual(list(b.cells(opts)), [(50, "mixed")])
        opts = b.options(["--run", "--levels", "200", "--profile", "short"])
        self.assertEqual(list(b.cells(opts)), [(200, "short")])

    def test_ready_is_literal_loopback_only(self):
        frame = dict(ready=True, autonomous=True, listen_addr="127.0.0.1:45678")
        self.assertEqual(b.ready_origin(frame), "http://127.0.0.1:45678")
        for addr in ("0.0.0.0:1234", "localhost:5", "127.0.0.1:8799", "127.0.0.1:0",
                     "127.0.0.1:65536", "127.0.0.1:123@host:4", "127.0.0.1:42/path"):
            with self.subTest(addr=addr), self.assertRaises(ValueError):
                b.ready_origin(dict(frame, listen_addr=addr))
        with self.assertRaises(ValueError):
            b.ready_origin(dict(frame, autonomous=False))

    def test_fresh_credentials_and_no_environment_passthrough(self):
        poison = dict(HTTP_PROXY="bad", HTTPS_PROXY="bad", WB_GATEWAY_BIN="bad",
                      WB_CN_CHAT_UPSTREAM="bad", API_KEY="bad", ACCOUNTS_DIR="bad", HOME="bad")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, poison):
            root = Path(tmp)
            cmd, env = b.fixtures(root, 45678, "fixture", 500)
            self.assertEqual(cmd, [str(b.BINARY), "--autonomous", "--listen", "127.0.0.1:0",
                                   "--init-ledger", "--accounts-dir", str(root / "accounts"),
                                   "--usage-dir", str(root / "usage")])
            self.assertNotIn("bad", env.values())
            self.assertEqual(env["WB_CN_CHAT_UPSTREAM"], "http://127.0.0.1:45678")
            self.assertEqual(env["HOME"], tmp)
            config = json.loads((root / "accounts/settings.json").read_bytes())
            self.assertEqual(config["chat_concurrency"]["limit"], 500)
            self.assertEqual(config["api_keys"][0]["key"], "fixture")
            for uid in b.UIDS:
                a = json.loads((root / "accounts" / (uid + ".json")).read_bytes())
                self.assertEqual(a["proxy"], env["WB_CN_CHAT_UPSTREAM"])
                self.assertEqual(a["accessToken"], "synthetic-" + uid)
                self.assertEqual(a["realm"], "cn")
                self.assertNotIn("refreshToken", a)
            with self.assertRaises(FileExistsError):
                b.fixtures(root, 45678, "fixture", 10)


def stream_frames():
    usage = dict(choices=[dict(index=0, delta={}, finish_reason=None)], usage=b.USAGE)
    return [b": ping", b.frame({"role": "assistant"}), b.frame({"content": "sse-1"}),
            b.PART, b.PART, b.PART,
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            b"data: " + json.dumps(usage).encode(), b"data: [DONE]"]


class ParsingTests(unittest.TestCase):
    def parse(self, lines):
        stream = b.Stream("sse-1")
        for i, line in enumerate(lines):
            stream.feed(line.rstrip() + b"\r\n", i / 100)
        return stream

    def test_first_content_and_native_trailing_usage(self):
        stream = self.parse(stream_frames())
        self.assertTrue(stream.complete())
        self.assertEqual(stream.first, .02)
        with self.assertRaises(ValueError):
            stream.feed(b"data: [DONE]", 1)

    def test_incomplete_or_invalid_stream(self):
        lines = stream_frames()
        for i in (2, 4, 7, 8):
            self.assertFalse(self.parse(lines[:i] + lines[i+1:]).complete())
        for extra in (lines[6], lines[2], b'data: {"error":{}}', b"data: malformed"):
            with self.assertRaises(ValueError):
                self.parse(lines[:7] + [extra])
        with self.assertRaises(ValueError):
            self.parse(lines[:6] + lines[7:])

    def test_short_usage_and_marker(self):
        data = dict(choices=[dict(message=dict(content="short-1"), finish_reason="stop")], usage=b.USAGE)
        self.assertTrue(b.short_ok(data, "short-1"))
        self.assertFalse(b.short_ok(data, "short-2"))
        self.assertFalse(b.short_ok(dict(data, usage={}), "short-1"))

    def test_distributions_and_error_classes(self):
        samples = [b.Sample("short-0", 200, .2, .12), b.Sample("sse-1", 200, .3, .02),
                   b.Sample("short-2", 429, .1, error="http_429"),
                   b.Sample("sse-3", 200, .9, error="truncated"), b.Sample("sse-4", 0, 1, error="timeout")]
        stats = b.metrics(samples, 2)
        self.assertEqual((stats["errors"], stats["http_429"], stats["broken_streams"]), (3, 1, 1))
        self.assertEqual((stats["rps"], stats["output_tps"], stats["total_tps"]), (1, 8, 24))
        self.assertEqual(stats["latency_ms"], dict(p50=200, p95=300, p99=300))
        self.assertEqual(stats["ttft_ms"]["p50"], 20)
        self.assertEqual(stats["json_first_byte_ms"]["p50"], 120)
        self.assertIsNone(b.metrics(samples[2:], 1)["latency_ms"]["p50"])


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE extra(name);
            CREATE TABLE metadata(id,state);
            INSERT INTO metadata VALUES(1,'{"rows":2,"requests":2,"tokens":48,"credit":0.25}');
            CREATE TABLE events(id INTEGER PRIMARY KEY, raw, key, account, model, outcome,
                                prompt_tokens, completion_tokens, total_tokens, credit);
        """)
        self.mock = b.Mock()
        self.samples = []
        for i, mode in enumerate(("short", "sse")):
            uid, marker = b.UIDS[i], mode + "-" + str(i)
            self.mock.expected.add(marker)
            self.mock.seen[marker] += 1
            self.mock.accounts[uid] += 1
            self.samples.append(b.Sample(marker, 200, .3, .2))
            row = dict(request_id=str(i), gateway_event_id=f"{i}:0", key=b.KEY_ID, account=uid,
                       model=b.MODEL, realm="cn", outcome="completed", status=200, kind="chat",
                       engine="go", stream=i == 1, **b.USAGE)
            self.db.execute("INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?)",
                            (json.dumps(row), b.KEY_ID, uid, b.MODEL, "completed", 16, 8, 24, .125))

    def check(self):
        return b.reconcile(self.db, self.samples, self.mock)

    def test_balanced_and_duplicate_mock(self):
        result = self.check()
        self.assertTrue(result["ok"])
        self.assertEqual((result["total_tokens"], result["credit"]), (48, .25))
        self.mock.seen["short-0"] += 1
        self.assertIn("mock_mismatch", self.check()["issues"])

    def test_pending_and_unresolved(self):
        self.db.executemany("INSERT INTO extra VALUES(?)", [("hybrid_intent",), ("hybrid_unresolved",)])
        self.assertIn("unsettled", self.check()["issues"])

    def test_summary_mismatch(self):
        self.db.execute("UPDATE metadata SET state='{}'")
        self.assertEqual(self.check()["issues"], ["metadata_mismatch"])

    def test_wrong_ledger(self):
        for change in ("DELETE FROM events WHERE id=2", "UPDATE events SET total_tokens=23",
                       "UPDATE events SET credit=0", "UPDATE events SET outcome='failed'",
                       "UPDATE events SET raw=(SELECT raw FROM events WHERE id=1)"):
            with self.subTest(change=change):
                self.db.execute("SAVEPOINT fault")
                self.db.execute(change)
                self.assertIn("ledger_mismatch", self.check()["issues"])
                self.db.execute("ROLLBACK TO fault")
                self.db.execute("RELEASE fault")


if __name__ == "__main__":
    unittest.main()

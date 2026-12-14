"""Autonomous Go gateway, synthetic disk policy and loopback chat only."""
from contextlib import ExitStack, closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

if __package__:
    from . import mock_upstream
    from .test_compatibility import (AUTH, CHAT, KEY, MODEL, TEXT, MockUpstreamServer,
                                     build_synthetic_env, gateway_binary_path)
else:
    import mock_upstream
    from test_compatibility import (AUTH, CHAT, KEY, MODEL, TEXT, MockUpstreamServer,
                                    build_synthetic_env, gateway_binary_path)


HOST = "127.0.0.1"
CHAT_PATH = "/v1/chat/completions"


def replace_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf8")
    tmp.replace(path)


class Autonomous(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.up = stack.enter_context(MockUpstreamServer(host=HOST, seed=260))
        self.assertEqual(self.up.base_url, f"http://{HOST}:{self.up.port}")
        self.assertGreater(self.up.port, 0)
        accounts, usage, _ = build_synthetic_env(
            str(self.root), self.up.base_url, api_key=KEY, gateway_engine="go")
        self.accounts = Path(accounts)
        self.usage = Path(usage)
        self.db = self.usage / "ledger.sqlite3"
        self.assertTrue(self.db.is_file())
        self.settings = self.accounts / "settings.json"
        self.config = json.loads(self.settings.read_bytes())
        self.key = self.config["api_keys"][0]
        self.assertEqual(self.rows(), [])

    def rows(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM extra WHERE name IN "
                "('hybrid_intent','hybrid_unresolved')").fetchone()[0], 0)
            return [json.loads(raw) for raw, in db.execute(
                "SELECT raw FROM events WHERE id>0 ORDER BY id")]

    @contextmanager
    def gateway(self, *, panel=False):
        # Only the test driver uses Python. No supervisor, inherited credentials,
        # bootstrap, Python search path, proxy settings or production cwd.
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")}
        env.update(PATH="", HOME=str(self.root), USERPROFILE=str(self.root),
                   TEMP=str(self.root), TMP=str(self.root), TMPDIR=str(self.root),
                   APPDATA=str(self.root), LOCALAPPDATA=str(self.root),
                   WB_CN_CHAT_UPSTREAM=self.up.base_url)
        args = [gateway_binary_path(), "--autonomous", "--accounts-dir", str(self.accounts),
                "--usage-dir", str(self.usage), "--listen", HOST + ":0"]
        if panel:
            import sys
            args.extend(["--panel", "--python", sys.executable,
                         "--app-dir", str(Path(__file__).resolve().parents[2] / "backend")])
            env.update(WB_PROXY_CATALOG_REMOTE="off", WB_CREDITS_WARM_START="0",
                       WB_USAGE_WARMUP="0", WB_SUBBRIDGE_DATA_DIR=str(self.root / "bridge"),
                       WB_MEDIA_DIR=str(self.root / "media"), WB_PROXY_CATALOG_DIR=str(self.root / "catalog"))
        out, err = self.root / "ready.log", self.root / "gateway.log"
        with out.open("wb") as stdout, err.open("wb") as stderr, subprocess.Popen(
                args, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr) as proc:
            try:
                deadline = time.monotonic() + 10
                while b"\n" not in out.read_bytes():
                    if proc.poll() is not None or time.monotonic() >= deadline:
                        self.fail(f"no ready frame, exit={proc.poll()}: {err.read_bytes()[-500:]!r}")
                    time.sleep(.03)
                ready = json.loads(out.read_bytes().splitlines()[0])
                self.assertIs(ready["ready"], True)
                self.assertIs(ready["autonomous"], True)
                host, port = ready["listen_addr"].rsplit(":", 1)
                self.assertEqual(host, HOST)
                self.port = int(port)
                self.assertTrue(0 < self.port <= 65535)
                self.health(200)
                yield proc
                if not panel:
                    self.assertIsNone(proc.poll(), "gateway exited while stdin was closed")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                    if panel:
                        time.sleep(1)

    def exchange(self, body=None, auth=AUTH, path=CHAT_PATH):
        with closing(http.client.HTTPConnection(HOST, self.port, timeout=8)) as conn:
            if body is None:
                conn.request("GET", "/health")
            else:
                conn.request("POST", path, json.dumps(body).encode(),
                             {"Content-Type": "application/json", **auth})
            with conn.getresponse() as res:
                return res.status, res.headers.get_content_type(), res.read()

    def health(self, expected):
        deadline = time.monotonic() + 5
        while True:
            code, _, raw = self.exchange()
            if code == expected or time.monotonic() >= deadline:
                self.assertEqual(code, expected, raw)
                status = json.loads(raw)
                self.assertEqual(status["engine"], "go")
                self.assertIs(status["autonomous"], True)
                self.assertIs(status["ok"], expected == 200)
                return
            time.sleep(.15)

    def denied(self, codes, auth=AUTH):
        before = self.up.state.snapshot()["total_calls"]
        rows = self.rows()
        code, _, raw = self.exchange(CHAT, auth)
        self.assertIn(code, codes, raw)
        self.assertNotIn(KEY.encode(), raw)
        self.assertEqual(self.up.state.snapshot()["total_calls"], before)
        self.assertEqual(self.rows(), rows)

    def chat(self, *, stream=False, account=None):
        before = self.up.state.snapshot()["total_calls"]
        body = dict(CHAT, stream=stream)
        if stream:
            body["stream_options"] = {"include_usage": True}
        code, mime, raw = self.exchange(body)
        self.assertEqual(code, 200, raw)
        if stream:
            self.assertEqual(mime, "text/event-stream")
            data = [line[5:].strip() for line in raw.splitlines() if line.startswith(b"data:")]
            self.assertEqual(data[-1:], [b"[DONE]"])
            chunks = [json.loads(item) for item in data[:-1]]
            choices = [c for frame in chunks for c in frame["choices"]]
            self.assertEqual("".join(c["delta"].get("content") or "" for c in choices), "tail-ok")
            self.assertEqual([c["finish_reason"] for c in choices if c.get("finish_reason")],
                             ["stop"])
            self.assertEqual(chunks[-2]["choices"][0]["finish_reason"], "stop")
            usage = chunks[-1]["usage"]
        else:
            self.assertEqual(mime, "application/json")
            result = json.loads(raw)
            self.assertEqual(result["choices"][0]["message"]["content"], "tail-ok")
            self.assertEqual(result["choices"][0]["finish_reason"], "stop")
            usage = result["usage"]
        self.settled(before, stream, usage["total_tokens"], account)

    def settled(self, before, stream, total_tokens, account=None):
        # The mock records the request in its finally block after sending DONE.
        deadline = time.monotonic() + 2
        while self.up.state.snapshot()["total_calls"] == before and time.monotonic() < deadline:
            time.sleep(.01)
        calls = self.up.state.snapshot()["calls"]
        self.assertEqual(len(calls), before + 1)
        call = calls[-1]
        self.assertEqual(call["path"], "/v2/chat/completions")
        rows = self.rows()
        self.assertEqual(len(rows), len(calls))
        self.assertEqual(len({row["request_id"] for row in rows}), len(rows))
        row = rows[-1]
        self.assertEqual((row["key"], row["engine"], row["outcome"], row["stream"]),
                         (self.key["id"], "go", "completed", stream))
        self.assertEqual(row["account"], call["account"])
        if account is not None:
            self.assertEqual(row["account"], account)
        self.assertGreater(call["total_tokens"], 0)
        self.assertEqual(row["total_tokens"], call["total_tokens"])
        self.assertEqual(total_tokens, call["total_tokens"])
        self.assertAlmostEqual(row["credit"], call["credit"])
        self.assertNotIn(KEY, json.dumps(row))

    def named_events(self, raw):
        frames = []
        for block in raw.replace(b"\r\n", b"\n").split(b"\n\n"):
            if not block.strip():
                continue
            event, data = block.splitlines()
            self.assertTrue(event.startswith(b"event: "))
            self.assertTrue(data.startswith(b"data: "))
            frame = json.loads(data[6:])
            self.assertEqual(frame["type"], event[7:].decode())
            frames.append(frame)
        return frames

    def test_responses_and_messages(self):
        self.config["enable_anthropic_messages"] = True
        replace_json(self.settings, self.config)
        with self.gateway():
            for path, body, auth in (
                    ("/v1/responses", dict(model=MODEL, input=TEXT), AUTH),
                    ("/v1/messages", dict(CHAT, max_tokens=32),
                     {"X-Api-Key": KEY, "anthropic-version": "2023-06-01"})):
                for stream in (False, True):
                    with self.subTest(path=path, stream=stream):
                        before = self.up.state.snapshot()["total_calls"]
                        code, mime, raw = self.exchange(dict(body, stream=stream), auth, path)
                        self.assertEqual(code, 200, raw)
                        self.assertEqual(mime, "text/event-stream" if stream else "application/json")
                        if path == "/v1/responses":
                            tokens = self.responses_tokens(raw, stream)
                        else:
                            tokens = self.messages_tokens(raw, stream)
                        self.settled(before, stream, tokens)

    def responses_tokens(self, raw, stream):
        if stream:
            frames = self.named_events(raw)
            self.assertEqual(frames[0]["type"], "response.created")
            self.assertEqual(frames[-1]["type"], "response.completed")
            self.assertEqual("".join(f["delta"] for f in frames
                                     if f["type"] == "response.output_text.delta"), "tail-ok")
            result = frames[-1]["response"]
        else:
            result = json.loads(raw)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["output_text"], "tail-ok")
        return result["usage"]["total_tokens"]

    def messages_tokens(self, raw, stream):
        if stream:
            frames = self.named_events(raw)
            self.assertEqual(frames[0]["type"], "message_start")
            self.assertEqual([f["type"] for f in frames[-2:]], ["message_delta", "message_stop"])
            self.assertEqual(frames[-2]["delta"]["stop_reason"], "end_turn")
            text = "".join(f["delta"]["text"] for f in frames if f["type"] == "content_block_delta")
            usage = frames[-2]["usage"]
        else:
            result = json.loads(raw)
            self.assertEqual(result["type"], "message")
            self.assertEqual(result["stop_reason"], "end_turn")
            text = "".join(part["text"] for part in result["content"] if part["type"] == "text")
            usage = result["usage"]
        self.assertEqual(text, "tail-ok")
        return (usage["input_tokens"] + usage["output_tokens"] +
                usage["cache_read_input_tokens"] + usage["cache_creation_input_tokens"])

    def test_direct_chat_sse_and_restart(self):
        with self.gateway():
            self.denied((401,), {})
            self.denied((401,), {"Authorization": "Bearer invalid-test-key"})
            self.chat()
            first = self.rows()[0]
            self.chat(stream=True)
        with self.gateway():
            self.assertEqual(self.rows()[0], first)
            self.assertEqual(len(self.rows()), 2)
            self.denied((401,), {})
            self.chat()

    def test_credit_survives_restart(self):
        self.key["credit_limit"] = .01
        replace_json(self.settings, self.config)
        usage = dict(prompt_tokens=40, completion_tokens=5, total_tokens=45, credit=.01)
        with patch.object(mock_upstream, "_deterministic_usage", return_value=usage):
            with self.gateway():
                self.chat()
                self.denied((403,))
            with self.gateway():
                self.denied((403,))
                self.key["credit_limit"] = .02
                replace_json(self.settings, self.config)
                self.health(200)
                self.chat()
                self.denied((403,))

    def test_daily_token_quota(self):
        self.key["daily_token_limit"] = 1  # settings unit is one million tokens
        replace_json(self.settings, self.config)
        usage = dict(prompt_tokens=999995, completion_tokens=5, total_tokens=1000000, credit=.01)
        with patch.object(mock_upstream, "_deterministic_usage", return_value=usage), self.gateway():
            self.chat()
            self.denied((403,))

    def test_live_revoke_and_settings_recovery(self):
        with self.gateway():
            self.chat()
            self.key["enabled"] = False
            replace_json(self.settings, self.config)
            self.denied((401, 403, 503))  # no stale authorization during reload
            self.health(200)
            self.denied((401, 403))
            self.key["enabled"] = True
            replace_json(self.settings, self.config)
            self.health(200)
            self.chat()
            self.settings.write_bytes(b'{"api_keys":[')
            self.health(503)
            self.denied((503,))
            replace_json(self.settings, self.config)
            self.health(200)
            self.chat()

    def test_account_replacement(self):
        first, second = "mock-cn-acct-1", "mock-cn-acct-2"
        active = self.accounts / (first + ".json")
        other = self.accounts / (second + ".json")
        account = json.loads(other.read_bytes())
        other.unlink()
        with self.gateway():
            self.chat(account=first)
            # Replace a credential in place. Neither the path nor settings
            # change; the watcher must pick up the new UID from its contents.
            replace_json(active, account)
            self.health(200)
            self.chat(account=second)
            replace_json(active, dict(account, enabled=False))
            self.denied((503,))
        replace_json(other, account)
        active.unlink()
        with self.gateway():
            self.chat(account=second)
            other.unlink()
            self.denied((503,))

    def test_restore_in_progress_blocks_traffic(self):
        control = self.accounts / ".wb-data-backup"
        control.mkdir()
        state = control / "state.json"
        with self.gateway():
            self.chat()
            replace_json(state, {"phase": "restoring"})
            self.health(503)
            self.denied((503,))
            replace_json(state, {"phase": "restored"})
            self.health(200)
            self.chat()


if __name__ == "__main__":
    unittest.main(verbosity=2)

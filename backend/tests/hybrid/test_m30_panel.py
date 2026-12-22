"""M30 public contracts. WB_GATEWAY_BIN may point at a private integration build."""
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

if __package__:
    from .mock_upstream import _fingerprint
    from .test_compatibility import AUTH, CHAT, MODEL, TEXT, gateway_binary_path, request, sandbox
else:
    from mock_upstream import _fingerprint
    from test_compatibility import AUTH, CHAT, MODEL, TEXT, gateway_binary_path, request, sandbox


CHAT_PATH = "/v1/chat/completions"
PUBLIC = "m30-public"
PROMPT = {"role": "system", "content": "m30 gateway instruction"}
SETTINGS = {
    "prompt": {"mode": "append", "text": PROMPT["content"]},
    "unified_models_enabled": True,
    "unified_models": {PUBLIC: {"cn": MODEL, "intl": "wrong-realm"}},
}


@contextmanager
def autonomous(gw):
    """Reuse the isolated Python fixture's data and network guard, bypass its launcher."""
    root = Path(gw.acc_dir).parent
    binary = Path(os.environ.get("WB_GATEWAY_BIN") or gateway_binary_path()).resolve(strict=True)
    args = [str(binary), "--autonomous", "--panel", "--python", sys.executable,
            "--app-dir", gw.repo_dir, "--accounts-dir", gw.acc_dir,
            "--usage-dir", gw.usage_dir, "--listen", "127.0.0.1:0"]
    ready = root / "ready.log"
    log = root / "go.log"
    with ready.open("wb") as out, log.open("wb") as err, subprocess.Popen(
            args, cwd=root, env=dict(gw.env, WB_GATEWAY_BIN=str(binary)),
            stdin=subprocess.DEVNULL, stdout=out, stderr=err) as proc:
        try:
            deadline = time.monotonic() + 20
            while b"\n" not in ready.read_bytes():
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError(f"Go startup failed: {log.read_bytes()[-600:]!r}")
                time.sleep(.05)
            frame = json.loads(ready.read_bytes().splitlines()[0])
            host, port = frame["listen_addr"].rsplit(":", 1)
            if host != "127.0.0.1" or not frame["ready"] or not frame["autonomous"]:
                raise AssertionError("expected autonomous loopback listener")
            gw.port = int(port)
            while True:
                code, health = request(gw, "/health")
                if code == 200 and health.get("panel") and health.get("autonomous") and health.get("engine") == "go":
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError(f"panel not healthy: {health}")
                time.sleep(.1)
            yield
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            # The supervised Python worker exits on stdin EOF.
            time.sleep(3 if os.name == "nt" else 1)


class M30(unittest.TestCase):
    def test_python_reference(self):
        self.exercise("python")

    def test_go_panel(self):
        self.exercise("go")

    def test_retry_transient(self):
        with sandbox("go", settings={**SETTINGS, "go_retry_transient": True}) as (gw, up):
            with autonomous(gw):
                code, _ = request(gw, CHAT_PATH, dict(CHAT, messages=[
                    {"role": "user", "content": "[mock:fail_500_once]"}]), AUTH)
                self.assertEqual(code, 200)
                self.assertEqual(up.state.snapshot()["total_calls"], 2)

    def exercise(self, engine):
        with sandbox(engine, settings=SETTINGS) as (gw, up):
            self.gw = gw
            self.state = up.state
            with autonomous(gw) if engine == "go" else gw:
                self.routes(engine)
                if engine == "go":
                    for path in ("/v1/tools/search", "/v1/tools/fetch", "/v1/tools/search_fetch"):
                        with self.subTest(tool=path):
                            self.assertEqual(request(gw, path, {}, {})[0], 401)
                            code, reply = request(gw, path, {}, AUTH)
                            self.assertIn(code, (400, 404, 422), reply)
                            if code == 404:
                                self.assertNotEqual((reply.get("error") or {}).get("message"), "not found", reply)
                    with self.subTest(case="mcp_managed_panel"):
                        self.assertEqual(request(gw, "/mcp", {}, {})[0], 401)
                        code, reply = request(gw, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}, AUTH)
                        self.assertEqual(code, 200, reply)
                        self.assertEqual(reply["result"]["protocolVersion"], "2025-03-26")
                        code, reply = request(gw, "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_credit_balance", "arguments": {}}}, AUTH)
                        self.assertEqual(code, 200, reply)
                        self.assertFalse(reply["result"]["isError"], reply)
                        code, reply = request(gw, "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_model_remaining", "arguments": {}}}, AUTH)
                        self.assertEqual(code, 200, reply)
                        self.assertFalse(reply["result"]["isError"], reply)
                        self.assertIn("models", reply["result"]["structuredContent"])
                for stream in (True, False):
                    with self.subTest(case="mid_abort", stream=stream):
                        self.abort(engine, stream)
                    with self.subTest(case="immediate recovery", stream=stream):
                        self.chat(CHAT)
            # Keep both the ledger and policy files across the restart.
            with autonomous(gw) if engine == "go" else gw:
                with self.subTest(case="restart recovery"):
                    self.chat(CHAT)

    def post(self, path, body, headers=AUTH):
        before = self.state.snapshot()["total_calls"]
        code, reply = request(self.gw, path, body, headers)
        deadline = time.monotonic() + 2
        while self.state.snapshot()["total_calls"] == before and time.monotonic() < deadline:
            time.sleep(.01)
        calls = self.state.snapshot()["calls"][before:]
        self.assertEqual(len(calls), 1, (code, str(reply)[:200]))
        self.assertEqual(calls[0]["model"], MODEL)
        return code, reply, calls[0]

    def chat(self, body, path=CHAT_PATH, headers=AUTH):
        code, reply, call = self.post(path, body, headers)
        self.assertEqual(code, 200, str(reply)[:200])
        self.assertEqual(reply["object"], "chat.completion")
        self.assertEqual(reply["model"], body["model"])
        self.assertEqual(reply["choices"][0]["message"]["content"], "tail-ok")
        self.assertEqual(reply["choices"][0]["finish_reason"], "stop")
        return call

    def routes(self, engine):
        with self.subTest(case="OPTIONS"):
            with closing(http.client.HTTPConnection(self.gw.host, self.gw.port, timeout=5)) as conn:
                conn.request("OPTIONS", CHAT_PATH, headers={
                    "Origin": "http://localhost", "Access-Control-Request-Method": "POST"})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 204)
                    self.assertEqual(response.read(), b"")
                    self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "*")
                    self.assertIn("POST", response.getheader("Access-Control-Allow-Methods", ""))
                    self.assertTrue(response.getheader("Access-Control-Allow-Headers"))
            self.assertEqual(self.state.snapshot()["total_calls"], 0)

        for prefix in ("/v1", ""):
            with self.subTest(case="count_tokens", prefix=prefix):
                self.assertEqual(request(self.gw, prefix + "/messages/count_tokens", CHAT, AUTH),
                                 (200, {"input_tokens": 7}))
                self.assertEqual(self.state.snapshot()["total_calls"], 0)

        with self.subTest(case="append"):
            original = {"role": "system", "content": "client instruction"}
            call = self.chat(dict(CHAT, messages=[original, *CHAT["messages"]]))
            self.assertEqual(call["msgs_sha"], _fingerprint([original, PROMPT, *CHAT["messages"]]))

        with self.subTest(case="unified model"):
            self.chat(dict(CHAT, model=PUBLIC))

        with self.subTest(case="2 MiB plus tail"):
            msg = {"role": "user", "content": "x" * (2 * 1024 * 1024) + TEXT}
            call = self.chat(dict(CHAT, messages=[msg]))
            self.assertEqual(call["without_system_sha"], _fingerprint([msg]))

        with self.subTest(case="session_id"):
            # A header and a body key must address the same sticky binding.
            first = self.chat(CHAT, headers={**AUTH, "X-Session-Id": "m30-thread"})
            for _ in range(2):
                self.assertEqual(self.chat(dict(CHAT, session_id="m30-thread"))["account"],
                                 first["account"])

        for prefix in ("/v1", ""):
            with self.subTest(case="completions", prefix=prefix):
                code, reply, _ = self.post(prefix + "/completions", dict(model=MODEL, prompt=TEXT))
                self.assertEqual(code, 200)
                if engine == "go":
                    self.assertEqual(reply["object"], "text_completion")
                    self.assertEqual(reply["choices"][0]["text"], "tail-ok")
                else:
                    self.assertEqual(reply["object"], "chat.completion")
                    self.assertTrue(reply["choices"][0]["message"]["content"])
            with self.subTest(case="compact", prefix=prefix):
                code, reply, _ = self.post(prefix + "/responses/compact",
                                           dict(model=MODEL, input=CHAT["messages"]))
                self.assertEqual(code, 200)
                self.assertEqual(reply["status"], "completed")
                self.assertEqual(reply["output"][0]["type"], "compaction")
                self.assertTrue(reply["output"][0]["encrypted_content"])

        for uid in ("mock-cn-acct-2", "mock-cn-acct-2", "mock-cn-acct-1"):
            with self.subTest(case="pinned", uid=uid):
                self.assertEqual(self.chat(CHAT, "/u/" + uid + CHAT_PATH)["account"], uid)

    def abort(self, engine, stream):
        body = dict(CHAT, stream=stream, messages=[dict(role="user", content="[mock:mid_abort] hi")])
        code, reply, call = self.post(CHAT_PATH, body)
        self.assertEqual(call["mode"], "mid_abort")
        self.assertTrue(call["emitted_content"])
        if engine == "python" and not stream and code == 200:
            # Classic aggregation can return an empty success after a socket reset.
            # Only use that case as a recovery baseline. Go must signal an error.
            self.assertIn(reply["choices"][0]["message"]["content"], ("", "partial-chunk-"))
            return
        if code == 200 and stream:
            self.assertIsInstance(reply, list)
            self.assertTrue(reply, "empty SSE after mid_abort")
            if engine == "python" and not reply[-1].get("error"):
                # A reset can arrive after classic has already forwarded the delta.
                choices = [c for event in reply for c in event.get("choices", [])]
                self.assertFalse(any(c.get("finish_reason") for c in choices))
                self.assertEqual("".join(c["delta"].get("content") or "" for c in choices),
                                 "partial-chunk-")
            else:
                self.assertTrue(reply[-1].get("error"), str(reply)[:300])
        else:
            self.assertTrue(500 <= code < 600, (code, str(reply)[:300]))
            self.assertTrue(reply.get("error"))


if __name__ == "__main__":
    unittest.main()

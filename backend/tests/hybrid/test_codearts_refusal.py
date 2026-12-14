"""CodeArts moderation must never penalize a credential or replay the prompt."""
from contextlib import closing, contextmanager
import http.client
import json
from pathlib import Path
import sqlite3
import unittest

if __package__:
    from . import test_deep_engine as deep, test_deep_providers as providers
    from .test_provider_compat import _fake_codearts as fake
else:
    import test_deep_engine as deep
    import test_deep_providers as providers
    from test_provider_compat import _fake_codearts as fake

UIDS = ("ca-one", "ca-two")
MODEL = "GLM-5.2"  # Offline catalog entry. All provider endpoints are loopback.
PROMPT = "fixture-private-prompt-8a1d"
DETAIL = "fixture-private-upstream-reason-b62e"
MESSAGE = "CodeArts content blocked by upstream moderation"
ERROR = {"error_code": "InferHub.ModelArts.81011.403", "error_msg": DETAIL}
CHAT = dict(model=MODEL, messages=[dict(role="user", content=PROMPT)])


@contextmanager
def gateway(mode):
    keys = [dict(id=uid, key=deep.KEY + uid, realm="codearts", enabled=True,
                 accounts=[uid] if uid in UIDS else []) for uid in ("pool", *UIDS)]
    server, url, state = fake.start_server()
    try:
        if mode == "http":
            state.chat_error = (403, ERROR)
            state.chat_error_remaining = 1
        else:
            state.embedded_error = ERROR
            if mode == "midstream":
                # The fake creates a handler class per server. Prefix the rejection
                # with real delta frames, without modifying the shared mock.
                handler = server.RequestHandlerClass
                send = handler._send_sse
                prefix = b"".join(fake._sse_chunks(state, MODEL).splitlines(True)[:2])

                def send_partial(self, raw):
                    send(self, prefix + raw if state.embedded_error else raw)

                handler._send_sse = send_partial

        with deep.sandbox("go", settings={"api_keys": keys}, **deep.DEEP) as (gw, upstream):
            ca = providers.wb_codearts
            ca.save_config(gw.acc_dir, dict(enabled=True, credits_auto_claim=False))
            for uid in UIDS:
                ca.save_auth(gw.acc_dir, dict(user_id=uid, domain_id=state.domain_id,
                             cloud_dragon_token=state.token, access_key_id="mock-" + uid,
                             secret_access_key=state.secret_key, expiration=state.expiration,
                             tasks_enabled=False))
            gw.env.update(WB_CODEARTS_SNAP_HOST=url, WB_CODEARTS_STS_HOST=url,
                          WB_CODEARTS_BENEFIT_HOST=url, WB_CODEARTS_PORTAL_HOST=url + "/portal",
                          WB_CODEARTS_SNAP_MANAGER=url + "/snap-manager")
            with gw:
                yield gw, state, upstream
    finally:
        fake.stop_server(server)


def calls(state):
    return [req for req in state.requests if req["path"] == "/api/v2/chat/completions"]


class CodeArtsRefusal(unittest.TestCase):
    def assert_clean(self, *data):
        encoded = json.dumps(data, ensure_ascii=False)
        for private in (PROMPT, DETAIL, deep.KEY, ERROR["error_code"]):
            self.assertNotIn(private, encoded)

    def refusal(self, gw, mode):
        headers = {"X-Api-Key": deep.KEY + "pool", "Content-Type": "application/json"}
        payload = json.dumps(dict(CHAT, stream=mode != "http")).encode()
        with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=12)) as conn:
            conn.request("POST", deep.PATH, payload, headers)
            with conn.getresponse() as res:
                raw = res.read().decode()
                self.assert_clean(raw)
                if mode == "midstream":
                    self.assertEqual(res.status, 200)
                    self.assertEqual(res.headers.get_content_type(), "text/event-stream")
                    self.assertNotIn("[DONE]", raw)
                    frames = [json.loads(line[5:]) for line in raw.splitlines()
                              if line.startswith("data:")]
                    self.assertTrue(any(c["delta"].get("content") for f in frames[:-1]
                                        for c in f.get("choices", [])))
                    self.assertFalse(any(c.get("finish_reason") for f in frames
                                         for c in f.get("choices", [])))
                    self.assertEqual(sum("error" in f for f in frames), 1)
                    error = frames[-1]["error"]
                else:
                    self.assertEqual(res.status, 403, raw)
                    error = json.loads(raw)["error"]
                    self.assertEqual(error["code"], 403)
                self.assertEqual(error["message"], MESSAGE)

    def check_case(self, mode):
        with gateway(mode) as (gw, state, upstream):
            self.refusal(gw, mode)
            self.assertEqual(len(calls(state)), 1)
            self.assertIn(PROMPT, calls(state)[0]["body"])
            failed, = deep.rows(gw)
            uid = failed["account"]
            self.assertIn(uid, UIDS)
            self.assertIn("Access=mock-" + uid + ",", calls(state)[0]["headers"]["authorization"])
            self.assertEqual((failed["engine"], failed["realm"], failed["key"]),
                             ("go", "codearts", "pool"))
            self.assertEqual((failed["status"], failed["outcome"], failed["error_code"],
                              failed["message"]), (403, "failed", "81011", MESSAGE))
            self.assertIs(failed["auto_retry"], False)
            self.assertEqual(failed["credit"], 0)
            self.assertEqual(failed.get("total_tokens", 0), 0)
            self.assert_clean(failed)
            path = Path(gw.usage_dir, "ledger.sqlite3")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                for raw, in db.execute("SELECT data FROM extra WHERE name GLOB 'hybrid_state_v1:cooldown:*'"):
                    self.assertEqual(json.loads(raw)["entries"], [])

            # Pin the very next call to the refused account. Then demonstrate
            # that a second eligible account really existed during the refusal.
            state.embedded_error = None
            for n, target in enumerate((uid, next(u for u in UIDS if u != uid)), 2):
                body = dict(CHAT, messages=[dict(role="user", content="ordinary follow-up")])
                status, reply = deep.request(gw, deep.PATH, body, {"X-Api-Key": deep.KEY + target})
                self.assertEqual(status, 200, reply)
                self.assertEqual(reply["choices"][0]["message"]["content"], state.chat_text)
                self.assertEqual(len(calls(state)), n)
                self.assertIn("Access=mock-" + target + ",", calls(state)[-1]["headers"]["authorization"])
                rows = deep.rows(gw)
                self.assertEqual(len(rows), n)
                self.assertEqual(rows[0], failed)
                row = rows[-1]
                self.assertEqual((row["account"], row["outcome"], row["total_tokens"]),
                                 (target, "completed", 5))
                self.assertIs(row["auto_retry"], False)
            status = gw.hybrid_status()
            self.assertTrue(status["independent"])
            self.assertEqual((status["ipc_calls"], status["unresolved"], status["pending_settlements"]),
                             (0, 0, 0))
            self.assertEqual(upstream.state.snapshot()["total_calls"], 0)
            self.assert_clean(rows, status)

    def test_http_403(self):
        self.check_case("http")

    def test_sse_before_output(self):
        self.check_case("sse")

    def test_sse_after_delta(self):
        self.check_case("midstream")


if __name__ == "__main__":
    unittest.main(verbosity=2)

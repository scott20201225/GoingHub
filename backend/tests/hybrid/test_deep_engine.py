"""Functional acceptance for the direct Go path. All credentials are synthetic."""
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import time
import unittest

if __package__:
    from .test_compatibility import sandbox, request, MODEL, AUTH, CHAT, TEXT, KEY, gateway_binary_path
else:
    from test_compatibility import sandbox, request, MODEL, AUTH, CHAT, TEXT, KEY, gateway_binary_path

DEEP = dict(native=["chat", "responses", "messages"],
            overrides={"WB_GATEWAY_DEEP": "1", "WB_ENABLE_ANTHROPIC_MESSAGES": "1"})
PATH = "/v1/chat/completions"


def rows(gw):
    with closing(sqlite3.connect(Path(gw.usage_dir, "ledger.sqlite3"))) as db:
        return [json.loads(r[0]) for r in db.execute("SELECT raw FROM events WHERE id>0 ORDER BY id")]


class DeepEngine(unittest.TestCase):
    def test_local_and_upstream_bad_requests_are_distinct(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            for extra in ({"private_field": "private_value"}, {"tools": "private_tool"}):
                code, result = request(gw, PATH, dict(CHAT, **extra), AUTH)
                self.assertEqual(code, 400)
                self.assertIn("gateway validation:", str(result))
                self.assertNotIn("private", str(result))
            self.assertEqual(up.state.snapshot()["total_calls"], 0)
            self.assertEqual(rows(gw), [])
            body = dict(CHAT, messages=[dict(role="user", content="[mock:fail_400]")])
            code, result = request(gw, PATH, body, AUTH)
            self.assertEqual(code, 400)
            self.assertIn("upstream rejected request (HTTP 400)", str(result))
            self.assertEqual(up.state.snapshot()["total_calls"], 1)
            self.assertEqual(len(rows(gw)), 1)
            self.assertNotIn("private-upstream-detail", str(result) + str(rows(gw)))

    def test_pi_ai_110_wire_compatibility(self):
        # Synthetic pi-ai 1.10.0 payloads with one tool and optional reasoning.
        schema = dict(type="object", properties={})
        tool = dict(name="lookup", description="test", parameters=schema)
        text = dict(type="text", text="hello", cache_control=dict(type="ephemeral"))
        for engine in ("go", "python"):
            opts = DEEP if engine == "go" else dict(overrides={"WB_ENABLE_ANTHROPIC_MESSAGES": "1"})
            with sandbox(engine, **opts) as (gw, up), gw:
                for high in (False, True):
                    chat = dict(model=MODEL, stream=True, store=False, max_completion_tokens=1024,
                                messages=[dict(role="system", content="demo"), dict(role="user", content="hello")],
                                stream_options=dict(include_usage=True), tools=[dict(type="function", function=tool)])
                    responses = dict(model=MODEL, stream=True, store=False, prompt_cache_key="demo",
                                     max_output_tokens=1024, tools=[dict(type="function", **tool)],
                                     input=[dict(role="developer", content="demo"),
                                            dict(role="user", content=[dict(type="input_text", text="hello")])],
                                     reasoning=dict(effort="none"))
                    messages = dict(model=MODEL, stream=True, max_tokens=1024, system=[dict(text, text="demo")],
                                    messages=[dict(role="user", content=[text])], thinking=dict(type="disabled"),
                                    tools=[dict(name="lookup", description="test", eager_input_streaming=True,
                                                input_schema=dict(schema, required=[]), cache_control=text["cache_control"])])
                    if high:
                        chat.update(reasoning_effort="high")
                        responses.update(reasoning=dict(effort="high", summary="auto"),
                                         include=["reasoning.encrypted_content"])
                        messages.update(max_tokens=8192, thinking=dict(type="enabled", budget_tokens=7168,
                                                                     display="summarized"))
                    for path, body in [(PATH, chat), ("/v1/responses", responses), ("/v1/messages", messages)]:
                        with self.subTest(engine=engine, path=path, high=high):
                            code, data = request(gw, path, body, AUTH)
                            self.assertEqual(code, 200)
                            self.assertIn("ok-mock-", str(data))
                self.assertEqual(up.state.snapshot()["total_calls"], 6)

    def test_independent(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            self.assertTrue(gw.hybrid_status()["independent"])
            for path, body in [(PATH, CHAT), ("/v1/responses", dict(input=TEXT, model=MODEL)),
                               ("/v1/messages", dict(CHAT, max_tokens=32))]:
                for stream in (False, True):
                    status, result = request(gw, path, dict(body, stream=stream), AUTH)
                    self.assertEqual(status, 200, (path, result))
                    self.assertIn("tail-ok", json.dumps(result))
            rt = gw.hybrid_status()
            self.assertEqual(rt["ipc_calls"], 0)
            self.assertEqual(rt["deep_settled"], 6)
            events = rows(gw)
            self.assertEqual(len({r["request_id"] for r in events}), 6)
            self.assertEqual(len(events), 6)
            import wb_ledger
            backup = Path(gw.usage_dir, "verify.sqlite3")
            with closing(sqlite3.connect(Path(gw.usage_dir, "ledger.sqlite3"))) as src, closing(sqlite3.connect(backup)) as dst:
                src.backup(dst)
            meta = wb_ledger.validate(backup)
            self.assertEqual(meta["rows"], 6)
            self.assertEqual(meta["tokens"], sum(r["total_tokens"] for r in events))
            self.assertAlmostEqual(meta["credit"], sum(r["credit"] for r in events))
            self.assertNotIn(KEY, json.dumps(events))
            for row in events:
                self.assertEqual(row["key"], "k_test_1")
                self.assertEqual(row["engine"], "go")
                self.assertGreater(row["total_tokens"], 0)

    def test_revoke(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            self.assertEqual(request(gw, PATH, CHAT)[0], 401)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            path = Path(gw.acc_dir, "settings.json")
            settings = json.loads(path.read_text(encoding="utf8"))
            settings["api_keys"][0]["enabled"] = False
            path.write_text(json.dumps(settings), encoding="utf8")
            self.assertIn(request(gw, PATH, CHAT, AUTH)[0], (401, 403, 503))
            time.sleep(2)
            self.assertIn(request(gw, PATH, CHAT, AUTH)[0], (401, 403))
            self.assertEqual(len(rows(gw)), 1)

    def test_retry(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            status, result = request(gw, PATH, dict(CHAT, messages=[
                dict(role="user", content="[mock:fail_429_once] hi")]), AUTH)
            self.assertEqual(status, 200, result)
            self.assertEqual(gw.hybrid_status()["native_attempts"], 2)
            self.assertEqual(len(rows(gw)), 1)
            self.assertTrue(rows(gw)[0]["auto_retry"])

    def test_refused_connection_settles_without_blocking_ledger(self):
        # Bind but do not listen. No HTTP request can reach a billable upstream.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            overrides = dict(DEEP["overrides"], WB_CN_CHAT_UPSTREAM=f"http://127.0.0.1:{port}")
            with sandbox("go", native=DEEP["native"], overrides=overrides) as (gw, up), gw:
                self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 502)
                rt = gw.hybrid_status()
                self.assertFalse(rt["blocked"])
                self.assertEqual(rt["unresolved"], 0)
                self.assertEqual([r["outcome"] for r in rows(gw)], ["failed"])
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_unknown_usage_blocks_replay(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            code, _ = request(gw, PATH, dict(CHAT, messages=[
                dict(role="user", content="[mock:mid_abort] hi")]), AUTH)
            self.assertEqual(code, 503)
            rt = gw.hybrid_status()
            self.assertTrue(rt["blocked"])
            self.assertEqual(rt["unresolved"], 1)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
            self.assertEqual(gw.hybrid_status()["native_attempts"], 1)

    def test_local_quota_does_not_cool_shared_account(self):
        keys = [dict(id="key"+str(i), key=KEY+str(i), realm="cn", models=[MODEL],
                     accounts=["mock-cn-acct-2"], daily_token_limit=i) for i in (0, 1)]
        with sandbox("go", settings={"api_keys": keys}, **DEEP) as (gw, up), gw:
            for i, limit, expected in [(0, 10, 200), (1, 1000001, 403), (0, 10, 200)]:
                auth = {"Authorization": "Bearer "+keys[i]["key"]}
                code, _ = request(gw, PATH, dict(CHAT, max_tokens=limit), auth)
                self.assertEqual(code, expected)
            self.assertEqual(up.state.snapshot()["total_calls"], 2)
            self.assertEqual([row["key"] for row in rows(gw)], ["key0", "key0"])

    def test_model_and_credit(self):
        entry = dict(id="capped", key=KEY, realm="cn", models=[MODEL],
                     accounts=["mock-cn-acct-2"], credit_limit=0.01)
        with sandbox("go", settings={"api_keys": [entry]}, **DEEP) as (gw, up), gw:
            self.assertEqual(request(gw, PATH, dict(CHAT, model="other"), AUTH)[0], 403)
            for _ in range(4):
                status, _ = request(gw, PATH, CHAT, AUTH)
                if status == 403:
                    break
                self.assertEqual(status, 200)
            self.assertEqual(status, 403)
            events = rows(gw)
            self.assertEqual({r["account"] for r in events}, {"mock-cn-acct-2"})
            self.assertGreaterEqual(sum(r["credit"] for r in events), 0.01)
            self.assertEqual(len(events), gw.hybrid_status()["native_attempts"])

    def test_gemini(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            path = "/v1beta/models/" + MODEL + ":generateContent"
            payload = {"contents": [{"role": "user", "parts": [{"text": TEXT}]}]}
            status, data = request(gw, path, payload, {"X-Goog-Api-Key": KEY})
            self.assertEqual(status, 200, data)
            self.assertIn("tail-ok", json.dumps(data))
            self.assertEqual(len(rows(gw)), 1)

    def test_media_budget_rejection_does_not_cool_shared_account(self):
        if __package__:
            from . import test_provider_compat as fixtures
        else:
            import test_provider_compat as fixtures
        keys = [dict(id="key"+str(i), key=KEY+str(i), realm="cn",
                     accounts=["mock-cn-acct-2"], credit_limit=0.01 if i else 0) for i in (0, 1)]
        with fixtures.ProviderCompatibility().media_gateway(
                settings={"api_keys": keys}, independent=True) as (gw, server):
            for i, expected in [(1, 402), (0, 200)]:
                code, result = request(gw, "/v1/images/generations",
                                       dict(model=fixtures.IMAGE, prompt="fixture", response_format="b64_json"),
                                       {"Authorization": "Bearer "+keys[i]["key"]})
                self.assertEqual(code, expected)
                if code == 402:
                    self.assertIn("gateway media: key media budget exceeded", str(result))
            self.assertEqual([r["status"] for r in rows(gw)], [402, 200])

    def test_media(self):
        if __package__:
            from . import test_provider_compat as fixtures
        else:
            import test_provider_compat as fixtures
        opts = {"embeddings": {"enabled": True}, "tts_enabled": True, "asr_enabled": True}
        with fixtures.ProviderCompatibility().media_gateway(settings=opts, independent=True) as (gw, server):
            code, result = request(gw, "/v1/embeddings", {"model": "bge-m3", "input": ["first", "second"]}, AUTH)
            self.assertEqual(code, 200, result)
            self.assertEqual([i["embedding"] for i in result["data"]], [[1, 0], [0, 1]])
            code, result = request(gw, "/v1/images/generations",
                                   dict(model=fixtures.IMAGE, prompt="fixture image", response_format="b64_json"), AUTH)
            self.assertEqual(code, 200, result)
            self.assertTrue(result["data"][0]["b64_json"])
            body = json.dumps({"model": "tts-1", "input": "fixture speech"}).encode()
            code, mime, wav = fixtures.binary_request(gw, "/v1/audio/speech", body, "application/json")
            self.assertEqual((code, mime), (200, "audio/wav"), wav[:200])
            form = (b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="sample.wav"'
                    b'\r\nContent-Type: audio/wav\r\n\r\n' + wav + b'\r\n--fixture--\r\n')
            code, mime, raw = fixtures.binary_request(gw, "/v1/audio/transcriptions", form,
                                                      "multipart/form-data; boundary=fixture")
            self.assertEqual(code, 200, raw[:150])
            self.assertEqual(json.loads(raw)["text"], "local transcript")
            self.assertEqual([r["kind"] for r in rows(gw)], ["embedding", "image", "tts", "asr"])
            self.assertEqual(gw.hybrid_status()["ipc_calls"], 0)

    def test_video(self):
        if __package__:
            from . import test_provider_compat as fixtures
        else:
            import test_provider_compat as fixtures
        with fixtures.ProviderCompatibility().media_gateway(independent=True) as (gw, server):
            body = dict(model=fixtures.VIDEO, prompt="fixture clip", seconds="5")
            status, job = request(gw, "/v1/videos?wait=1", body, AUTH)
            self.assertEqual(status, 202, job)
            self.assertEqual(job["status"], "completed")
            path = "/v1/videos/" + job["id"]
            self.assertEqual(request(gw, path, headers={"X-Api-Key": "other"})[0], 404)
            status, detail = request(gw, path, headers=AUTH)
            self.assertEqual(status, 200, detail)
            self.assertEqual(fixtures.binary_request(gw, detail["url"])[0], 401)
            self.assertEqual(fixtures.binary_request(gw, detail["url"], headers=AUTH),
                             (200, "video/mp4", fixtures.VIDEO_BYTES))
            self.assertEqual([(e["kind"], e["credit"]) for e in rows(gw)], [("video", 12.5)])

    def test_bound_providers(self):
        if __package__:
            from . import test_provider_compat as fixtures
        else:
            import test_provider_compat as fixtures
        from contextlib import ExitStack
        keys = [dict(id=name, realm=name, key=KEY + name, enabled=True) for name in ("codearts", "raccoon")]
        with ExitStack() as stack:
            ca_server, ca_url, ca = fixtures._fake_codearts.start_server()
            stack.callback(fixtures._fake_codearts.stop_server, ca_server)
            rac_server, rac, rac_url = fixtures._fake_raccoon.start_server()
            stack.callback(fixtures._fake_raccoon.stop_server, rac_server)
            gw, up = stack.enter_context(sandbox("go", **DEEP, settings={"api_keys": keys}))
            fixtures.configure_providers(gw, ca_url, ca, rac_url)
            stack.enter_context(gw)
            for realm, model, tokens in [("codearts", "GLM-5.2", 5), ("raccoon", "sn-kimi-k3", 18)]:
                with self.subTest(realm=realm):
                    code, body = request(gw, PATH, dict(CHAT, model=model), {"X-Api-Key": KEY+realm})
                    self.assertEqual(code, 200, body)
                    row = rows(gw)[-1]
                    self.assertEqual((row["realm"], row["key"], row["total_tokens"]), (realm, realm, tokens))
            self.assertEqual(gw.hybrid_status()["ipc_calls"], 0)

    def test_standalone(self):
        with sandbox("go", **DEEP) as (gw, up):
            cfg = dict(listen_addr="127.0.0.1:0", ledger_path=str(Path(gw.usage_dir, "ledger.sqlite3")),
                       policy=dict(keys=[dict(id="test", enabled=True, secret=KEY)],
                                   accounts=[dict(uid="mock", realm="cn", enabled=True,
                                                  url=up.base_url + "/v2/chat/completions")]))
            with subprocess.Popen([gateway_binary_path(), "--standalone"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True) as proc:
                try:
                    proc.stdin.write(json.dumps(cfg) + "\n")
                    proc.stdin.flush()
                    gw.port = int(json.loads(proc.stdout.readline())["listen_addr"].split(":")[-1])
                    status, result = request(gw, PATH, CHAT, AUTH)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(request(gw, "/settings")[0], 404)
                    self.assertEqual(len(rows(gw)), 1)
                finally:
                    proc.stdin.close()
                    proc.wait(timeout=10)
                self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()

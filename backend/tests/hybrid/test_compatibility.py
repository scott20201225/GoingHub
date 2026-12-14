"""M0/M1 public contract with synthetic accounts and loopback-only traffic."""
import http.client
import json
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
import unittest

if __package__:
    from ._harness import GatewayProcess, build_synthetic_env, gateway_binary_path
    from .mock_upstream import MockUpstreamServer
else:
    from _harness import GatewayProcess, build_synthetic_env, gateway_binary_path
    from mock_upstream import MockUpstreamServer

MODEL = "deepseek-v4.1-flash"
KEY = "synthetic-local-key"
AUTH = {"Authorization": "Bearer " + KEY}
TEXT = "[mock:short:text=tail-ok] hi"
CHAT = {"model": MODEL, "messages": [{"role": "user", "content": TEXT}]}

# Guard background workers as well as requests. The real M1 child receives
# literal loopback listen/internal addresses in its bootstrap frame.
_GUARD = """
import sys
def local_only(event, args):
    if event in ('socket.bind', 'socket.connect', 'socket.sendto'):
        address = args[-1]
        host = address[0] if isinstance(address, tuple) else None
    elif event in ('socket.getaddrinfo', 'socket.gethostbyname'):
        host = args[0]
    else:
        return
    if host not in ('127.0.0.1', '127.0.0.2', '::1', 'localhost'):
        raise OSError('non-loopback network disabled in hybrid tests')
sys.addaudithook(local_only)
"""


@contextmanager
def sandbox(engine, *, settings=None, lan=False, native=None, overrides=None, legacy=False):
    with tempfile.TemporaryDirectory() as tmp, MockUpstreamServer(seed=260) as up:
        root = Path(tmp)
        (root / "sitecustomize.py").write_text(_GUARD, encoding="utf8")
        accounts, usage, env = build_synthetic_env(
            tmp, up.base_url, api_key=KEY, gateway_engine=engine,
            native_routes=native or [], extra_settings=settings)
        if legacy:
            # Leave the harness's initialized SQLite directory untouched.
            usage = str(root / "legacy")
            Path(usage).mkdir()
        env.pop("API_KEY", None)
        env.update(PYTHONPATH=tmp, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                   USERPROFILE=tmp, HOME=tmp, APPDATA=tmp, LOCALAPPDATA=tmp,
                   WB_GATEWAY_BIN=gateway_binary_path(), WB_PROXY_CATALOG_DIR=str(root / "catalog"),
                   NO_PROXY="127.0.0.1,127.0.0.2,localhost")
        env.update(overrides or {})
        # --lan rewrites the literal default 127.0.0.1 to a wildcard.
        gw = GatewayProcess(accounts, usage, env, api_key=None,
                            host="127.0.0.2" if lan else "127.0.0.1",
                            extra_args=["--lan"] if lan else [],
                            log_path=str(root / "startup.log"))
        yield gw, up


def request(gw, path, body=None, headers=None, *, source=None):
    with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=12, source_address=source)) as conn:
        conn.request("GET" if body is None else "POST", path,
                     None if body is None else json.dumps(body).encode(),
                     {"Content-Type": "application/json", **(headers or {})})
        with conn.getresponse() as res:
            raw = res.read()
            if res.headers.get_content_type() == "text/event-stream":
                return res.status, [json.loads(line[5:]) for line in raw.splitlines()
                                    if line.startswith(b"data:") and line[5:].strip() != b"[DONE]"]
            return res.status, json.loads(raw)


def events(gw):
    db = Path(gw.usage_dir) / "ledger.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as cx:
        return cx.execute("SELECT realm, outcome, total_tokens, credit FROM events ORDER BY id").fetchall()


class Compatibility(unittest.TestCase):
    @contextmanager
    def gateway(self, engine, **options):
        options.setdefault("native", ["messages"])
        with sandbox(engine, **options) as (gw, up), gw:
            before = gw.hybrid_status()
            yield gw, up
            if engine == "go":
                after = gw.hybrid_status()
                self.assertEqual(before["generation"], after["generation"])
                self.assertGreater(sum(after["hits"]["delegate"].values()),
                                   sum(before["hits"]["delegate"].values()))
                self.assertFalse(sum(after["hits"].get("native", {}).values()))

    def test_aliases_large_post_and_gemini(self):
        settings = {"model_aliases_enabled": True, "model_aliases": {"local-alias": MODEL}}
        gemini = {"contents": [{"role": "user", "parts": [{"text": TEXT}]}]}
        cases = [
            ("/chat/completions", dict(CHAT, model="local-alias")),
            ("/completions", {"model": MODEL, "prompt": TEXT}),
            ("/v1/completions", {"model": MODEL, "prompt": TEXT}),
            ("/responses", {"model": MODEL, "input": TEXT}),
            ("/responses/compact", {"model": MODEL, "input": CHAT["messages"]}),
            ("/messages", dict(CHAT, max_tokens=128)),
            ("/u/mock-cn-acct-1/v1/chat/completions", CHAT),
            (f"/v1beta/models/{MODEL}:generateContent", gemini),
            (f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse", gemini),
            # The marker at the end must survive the entire public upload.
            ("/v1/chat/completions", {"model": MODEL, "messages": [
                {"role": "user", "content": "x" * (2 * 1024 * 1024) + TEXT}]}),
        ]
        for engine in ("python", "go"):
            with self.subTest(engine=engine), self.gateway(engine, settings=settings) as (gw, up):
                for index, (path, body) in enumerate(cases, 1):
                    with self.subTest(path=path):
                        status, reply = request(gw, path, body, AUTH)
                        self.assertEqual(status, 200, str(reply)[:300])
                        if path.startswith("/v1beta/"):
                            candidate = (reply[0] if isinstance(reply, list) else reply)["candidates"][0]
                            self.assertEqual(candidate["content"]["parts"][0]["text"], "tail-ok")
                        elif path == "/chat/completions":
                            self.assertEqual(reply["model"], "local-alias")
                        elif path == "/responses":
                            self.assertEqual(reply["output_text"], "tail-ok")
                        elif path == "/responses/compact":
                            self.assertEqual(reply["output"][0]["type"], "compaction")
                            self.assertTrue(reply["output"][0]["encrypted_content"])
                        elif path == "/messages":
                            self.assertEqual(reply["content"][0]["text"], "tail-ok")
                        elif path in ("/completions", "/v1/completions"):
                            self.assertEqual(reply["object"], "chat.completion")
                            self.assertTrue(reply["choices"][0]["message"]["content"])
                        else:
                            self.assertEqual(reply["choices"][0]["message"]["content"], "tail-ok")
                        calls = up.state.snapshot()["calls"]
                        self.assertEqual(len(calls), index)
                        self.assertEqual(calls[-1]["model"], MODEL)
                        rows = events(gw)
                        self.assertEqual(len(rows), index)
                        self.assertEqual(rows[-1][:3], ("cn", "completed", calls[-1]["total_tokens"]))
                        self.assertAlmostEqual(rows[-1][3], calls[-1]["credit"])

    def test_auth_panel_proxy_and_logout(self):
        for engine in ("python", "go"):
            with self.subTest(engine=engine), self.gateway(engine) as (gw, up):
                for header in ({"Authorization": KEY}, {"Authorization": f'bEaReR "{KEY}"'},
                               {"X-Api-Key": KEY}, {"Api-Key": KEY}, {}):
                    path = "/messages/count_tokens" + ("" if header else "?key=" + KEY)
                    status, reply = request(gw, path, CHAT, header)
                    self.assertEqual(status, 200)
                    self.assertGreater(reply["input_tokens"], 0)
                for path in ("/messages", "/chat/completions", "/responses"):
                    status, reply = request(gw, path, CHAT, {"Authorization": "bad", "X-Api-Key": KEY})
                    self.assertEqual(status, 401)
                    self.assertEqual(reply["error"]["type"],
                                     "authentication_error" if path == "/messages" else "invalid_request_error")
                self.assertEqual(request(gw, "/panel/login", {"password": "wrong"})[0], 401)
                token = gw._panel_login()
                panel = {"X-Panel-Token": token, "Origin": gw.base_url}
                for path in ("/settings", "/proxy/slots", "/codearts/accounts", "/raccoon/accounts"):
                    self.assertEqual(request(gw, path, headers=AUTH)[0], 401)
                    expected = 503 if path.endswith("/accounts") else 200
                    self.assertEqual(request(gw, path, headers=panel)[0], expected, path)
                forged = {"Origin": "http://127.0.0.2", "Cookie": "token=" + token,
                          "X-Forwarded-For": "127.0.0.1", "X-WB-Client-IP": "127.0.0.1"}
                self.assertEqual(request(gw, "/shutdown", {}, forged)[0], 401)
                self.assertEqual(request(gw, "/settings?token=" + token)[0], 401)
                slot = {"id": "local", "name": "mock", "url": up.base_url}
                save = "/proxy/slots/save"
                self.assertEqual(request(gw, save, {"slots": [slot]}, AUTH)[0], 401)
                self.assertEqual(request(gw, save, {"slots": {}}, panel)[0], 400)
                self.assertEqual(request(gw, save, {"slots": [slot]}, panel)[0], 200)
                for body in (None, {}):
                    status, reply = request(gw, "/proxy/slots", body, panel)
                    self.assertEqual(status, 200)
                    self.assertEqual([s["id"] for s in reply["slots"]], ["local"])
                self.assertEqual(request(gw, "/panel/logout", {}, panel), (200, {"ok": True}))
                self.assertEqual(request(gw, "/settings", headers=panel)[0], 401)
                self.assertEqual(request(gw, "/shutdown", {}, panel)[0], 401)
                self.assertEqual(up.state.snapshot()["total_calls"], 0)
                self.assertEqual(events(gw), [])

    def test_proxy_preserves_actual_loopback_peer(self):
        with self.gateway("go", settings={"ip_blacklist": ["127.0.0.2"]}) as (gw, up):
            for actual, spoof, expected in (("127.0.0.2", "127.0.0.1", 403),
                                            ("127.0.0.1", "127.0.0.2", 200)):
                headers = {**AUTH, "X-WB-Client-IP": spoof, "X-Forwarded-For": spoof,
                           "X-Real-IP": spoof, "Forwarded": "for=" + spoof}
                code, result = request(gw, "/messages/count_tokens", CHAT, headers, source=(actual, 0))
                self.assertEqual(code, expected)
                if code == 403:
                    self.assertEqual(result["error"]["type"], "ip_blocked")
            self.assertEqual(up.state.snapshot()["total_calls"], 0)
            self.assertEqual(events(gw), [])

    def test_lan_generated_key_on_loopback(self):
        for engine in ("python", "go"):
            with self.subTest(engine=engine), self.gateway(
                    engine, settings={"api_keys": []}, lan=True) as (gw, up):
                self.assertTrue(request(gw, "/health")[1]["api_key_required"])
                key = json.loads((Path(gw.acc_dir) / "settings.json").read_text("utf8"))["launcher_key"]
                self.assertTrue(key)
                for header in ({}, AUTH):
                    self.assertEqual(request(gw, "/messages/count_tokens", CHAT, header)[0], 401)
                self.assertEqual(request(gw, "/messages/count_tokens", CHAT, {"X-Api-Key": key})[0], 200)
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_disabled_routes_and_provider_failure_accounting(self):
        providers = ("codearts", "raccoon")
        keys = [{"id": name, "key": KEY + name, "enabled": True, "realm": name}
                for name in ("cn", *providers)]
        for engine in ("python", "go"):
            with self.subTest(engine=engine), self.gateway(
                    engine, settings={"api_keys": keys},
                    overrides={"WB_POOL_SCOPE": "text", "WB_POOL_SEPARATION": "1",
                               "WB_ENABLE_ANTHROPIC_MESSAGES": "0"}) as (gw, up):
                cn = {"X-Api-Key": KEY + "cn"}
                for prefix in ("", "/v1"):
                    for suffix in ("/images/generations", "/images/edits", "/videos",
                                   "/audio/speech", "/audio/transcriptions", "/embeddings"):
                        with self.subTest(route=prefix + suffix):
                            status, reply = request(gw, prefix + suffix, {}, cn)
                            self.assertEqual(status, 403, reply)
                            self.assertIn(reply["error"]["type"],
                                          ("pool_boundary", "permission_error", "invalid_request_error"))
                    self.assertEqual(request(gw, prefix + "/messages", CHAT, cn)[0], 400)
                self.assertEqual(request(gw, "/v1/images/strip-watermark", {}, cn)[0], 403)
                self.assertEqual(events(gw), [])
                for name in providers:
                    status, reply = request(gw, "/chat/completions", CHAT, {"X-Api-Key": KEY + name})
                    self.assertEqual(status, 400, reply)
                    self.assertIn("未启用", reply["error"]["message"])
                self.assertEqual(events(gw), [(name, "failed", 0, 0) for name in providers])
                self.assertEqual(up.state.snapshot()["total_calls"], 0)


if __name__ == "__main__":
    unittest.main()

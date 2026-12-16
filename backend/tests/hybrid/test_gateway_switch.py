"""M4 panel-controlled listener switches on synthetic loopback instances only."""
from contextlib import closing, contextmanager
import http.client
import json
from pathlib import Path
import sqlite3
import time
import unittest

if __package__:
    from .test_compatibility import AUTH, CHAT, MODEL, request, sandbox
else:
    from test_compatibility import AUTH, CHAT, MODEL, request, sandbox

API = "/settings/gateway"
CHAT_PATH = "/v1/chat/completions"
ALIAS = "/chat/completions"
ROUTES = ["chat", "responses", "messages"]


def options(state, mode, *, apply=True, fallback=False):
    return dict(mode=mode, fallback=fallback, apply=apply, generation=state["generation"])


@contextmanager
def instance(*, override="", missing=False, legacy=False):
    settings = {"model_aliases_enabled": True, "model_aliases": {"fixture-alias": MODEL}}
    with sandbox("python", legacy=legacy, settings=settings) as (gw, upstream):
        # The harness normally forces the selected engine via environment.
        # Let the panel own both settings unless exercising an explicit override.
        gw.env.pop("WB_GATEWAY_ENGINE", None)
        gw.env.pop("WB_GATEWAY_NATIVE_ROUTES", None)
        if override == "env":
            gw.env["WB_GATEWAY_ENGINE"] = "python"
        elif override == "cli":
            gw.extra_args.extend(["--gateway-engine", "python"])
        if missing:
            gw.env["WB_GATEWAY_BIN"] = str(Path(gw.usage_dir) / "absent-gateway")
        if legacy:
            (Path(gw.usage_dir) / "usage.jsonl").write_bytes(
                b'{"at":1700000000,"realm":"cn","model":"mock","total_tokens":7}\n')
        with gw:
            panel = {"X-Panel-Token": gw._panel_login(), "Origin": gw.base_url}
            yield gw, upstream, panel


class GatewaySwitch(unittest.TestCase):
    def status(self, gw, panel, *, switching=False):
        # Only GET may be repeated. A POST that lost its response may already
        # have changed generation and must never be resubmitted blindly.
        deadline = time.monotonic() + (40 if switching else 0)
        while True:
            self.assertIsNone(gw.proc.poll(), "Python supervisor exited")
            try:
                # The draining listener can send an HTML/plain 503 before
                # dispatching the JSON handler. Never ignore a malformed 200.
                with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=4)) as conn:
                    conn.request("GET", API, headers=panel)
                    with conn.getresponse() as response:
                        code = response.status
                        raw = response.read()
                        body = json.loads(raw) if code == 200 else raw[:200]
            except (ConnectionError, http.client.IncompleteRead, TimeoutError):
                if not switching or time.monotonic() >= deadline:
                    raise
            else:
                if code == 200 and body["state"] == "running":
                    break
                if not switching or code not in (200, 503) or time.monotonic() >= deadline:
                    self.fail((code, body))
            time.sleep(.1)
        self.assertIs(type(body["generation"]), int)
        for field in ("go_available", "sqlite", "pending"):
            self.assertIs(type(body[field]), bool, field)
        self.assertIsInstance(body["live"], dict)
        self.assertTrue(body["runtime"]["ok"])
        code, settings = request(gw, "/settings", headers=panel)
        self.assertEqual(code, 200)
        self.assertEqual(settings["gateway_runtime_engine"], body["runtime"]["active_engine"])
        self.assertEqual(body["processes"]["python"]["pid"], gw.proc.pid)
        child = body["processes"]["go"]
        if body["running"] == "python":
            self.assertIsNone(child)
            self.assertEqual(body["runtime"]["active_engine"], "python")
        else:
            self.assertGreater(child["pid"], 0)
            self.assertNotEqual(child["pid"], gw.proc.pid)
            self.assertEqual(body["runtime"]["active_engine"], "go")
            self.assertIsInstance(body["runtime"]["hits"], dict)
        if body["sqlite"]:
            self.assertEqual(body["ledger"], {"pending": 0, "unresolved": 0})
        return body

    def change(self, gw, panel, before, mode, *, apply=True, fallback=False):
        payload = options(before, mode, apply=apply, fallback=fallback)
        code, result = request(gw, API, payload, panel)
        self.assertEqual(code, 202 if apply else 200, result)
        self.assertTrue(result["ok"])
        self.assertIs(result["switching"], apply)
        after = self.status(gw, panel, switching=apply)
        self.assertEqual(after["generation"], before["generation"] + 1)
        self.assertEqual(after["override"], "")
        routes = ROUTES if mode == "native" else []
        self.assertEqual(after["saved"], dict(mode=mode, routes=routes, fallback=fallback))
        saved = json.loads((Path(gw.acc_dir) / "settings.json").read_text(encoding="utf8"))
        self.assertEqual(saved["gateway_engine"], "python" if mode == "python" else "go")
        self.assertEqual(saved["gateway_native_routes"], routes)
        self.assertIs(saved["gateway_fallback_python"], fallback)
        self.assertEqual(saved["model_aliases"]["fixture-alias"], MODEL)
        self.assertEqual(after["running"], mode if apply else before["running"])
        self.assertEqual(after["routes"], routes if apply else before["routes"])
        self.assertEqual(after["pending"], after["running"] != mode)
        return after

    def rejected(self, gw, panel, before, payload, code, reason):
        status, result = request(gw, API, payload, panel)
        self.assertEqual(status, code, result)
        self.assertEqual(result["error"]["message"], reason)
        after = self.status(gw, panel)
        for field in ("generation", "running", "saved", "routes", "pending", "override"):
            self.assertEqual(after[field], before[field], field)

    def chat(self, gw, path=CHAT_PATH):
        status, result = request(gw, path, dict(CHAT, model="fixture-alias"), AUTH)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["model"], "fixture-alias")
        self.assertEqual(result["choices"][0]["message"]["content"], "tail-ok")

    def test_switch_timeout_keeps_listener(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import wb_gateway_manager as module
        listener = Mock()
        proxy = SimpleNamespace(ACCOUNTS_DIR="", _HYBRID_SUPERVISOR=None)
        manager = module.Manager(proxy, SimpleNamespace())
        manager.attach(listener)
        self.assertTrue(manager.enter(listener))
        manager.state = "draining"
        self.assertFalse(manager.enter(listener))
        with patch.object(module, "DRAIN_SECONDS", .01):
            manager.drain()
        listener.shutdown.assert_not_called()
        self.assertEqual((manager.state, manager.reason), ("running", "drain_timeout"))
        manager.leave()
        self.assertTrue(manager.enter(listener))
        manager.leave()
        self.assertEqual(manager.active, 0)
        self.assertTrue(manager.await_exit())
        self.assertFalse(manager.enter(listener))

    def test_fallback_after_child_failure(self):
        if __package__:
            from .test_lifecycle import owned_child, psutil
        else:
            from test_lifecycle import owned_child, psutil
        if not psutil:
            self.skipTest("psutil needed to verify child ownership")
        with sandbox("go", settings={"gateway_fallback_python": True}) as (gw, up), gw:
            panel = {"X-Panel-Token": gw._panel_login(), "Origin": gw.base_url}
            self.assertTrue(self.status(gw, panel)["fallback"])
            child = owned_child(gw)
            child.kill()
            child.wait(timeout=5)
            after = self.status(gw, panel, switching=True)
            self.assertEqual(after["running"], "python")
            self.assertEqual(after["reason"], "go_failed")
            self.assertEqual(up.state.snapshot()["total_calls"], 0)
            self.assertEqual(request(gw, CHAT_PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(up.state.snapshot()["total_calls"], 1)

    def test_save_only_and_stale_generation(self):
        with instance() as (gw, up, panel):
            initial = self.status(gw, panel)
            self.assertEqual(initial["running"], "python")
            self.assertFalse(initial["pending"])
            self.assertTrue(initial["go_available"] and initial["sqlite"])
            saved = self.change(gw, panel, initial, "native", apply=False, fallback=True)
            self.assertTrue(saved["pending"])
            self.assertIsNone(saved["processes"]["go"])
            self.chat(gw)
            self.rejected(gw, panel, saved, options(initial, "python"), 409, "stale")
            restored = self.change(gw, panel, saved, "python", apply=False)
            self.assertFalse(restored["pending"])
            self.assertEqual(up.state.snapshot()["total_calls"], 1)

    def test_switch_cycle_and_billing(self):
        with instance() as (gw, up, panel):
            # Keep this original panel token, Python process and public address.
            address, pid = gw.base_url, gw.proc.pid
            initial = self.status(gw, panel)
            self.assertEqual((initial["running"], initial["override"]), ("python", ""))
            self.chat(gw)
            self.rejected(gw, panel, initial, options(initial, "passthrough"), 400, "invalid_options")
            native = self.change(gw, panel, initial, "native", fallback=True)
            self.assertEqual(request(gw, API, headers=AUTH)[0], 401)
            self.assertEqual(request(gw, API, options(native, "python"), AUTH)[0], 401)
            self.chat(gw, ALIAS)
            alias = self.status(gw, panel)
            self.assert_hits(native, alias, native=0, delegate=1)
            self.chat(gw)
            direct = self.status(gw, panel)
            self.assert_hits(alias, direct, native=1, delegate=0)
            for field in ("prepare_ms", "finish_ms"):
                self.assertGreaterEqual(direct["runtime"][field], 0)

            self.change(gw, panel, direct, "python")
            self.chat(gw)
            self.assertEqual((gw.base_url, gw.proc.pid), (address, pid))
            self.assertEqual(request(gw, "/settings", headers=panel)[0], 200)

            db = Path(gw.usage_dir) / "ledger.sqlite3"
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as cx:
                rows = [json.loads(raw) for raw, in cx.execute("SELECT raw FROM events ORDER BY id")]
                self.assertEqual(cx.execute("SELECT count(*) FROM extra WHERE name='hybrid_settled'").fetchone(),
                                 (1,))
            calls = up.state.snapshot()["calls"]
            self.assertEqual((len(rows), len(calls)), (4, 4))
            self.assertEqual([bool(r.get("gateway_event_id")) for r in rows],
                             [False, False, True, False])
            self.assertEqual(rows[2]["gateway_event_id"], rows[2]["request_id"] + ":0")
            for row, call in zip(rows, calls):
                self.assertEqual(row["outcome"], "completed")
                self.assertEqual(call["model"], MODEL)
                self.assertEqual(row["account"], call["account"])
                self.assertEqual(row["total_tokens"], call["total_tokens"])
                self.assertGreater(call["credit"], 0)
                self.assertAlmostEqual(row["credit"], call["credit"], places=12)

    def assert_hits(self, before, after, *, native, delegate):
        self.assertEqual(before["generation"], after["generation"])
        for bucket, expected in (("native", native), ("delegate", delegate), ("rejected", 0)):
            first = before["runtime"]["hits"][bucket]["chat"]
            last = after["runtime"]["hits"][bucket]["chat"]
            self.assertEqual(last - first, expected, bucket)

    def test_panel_auth_and_exact_options(self):
        with instance() as (gw, up, panel):
            initial = self.status(gw, panel)
            valid = options(initial, "python", apply=False)
            for headers in ({}, AUTH, {"X-Panel-Token": "invalid"}):
                for body in (None, valid):
                    self.assertEqual(request(gw, API, body, headers)[0], 401)
            for invalid in (dict(valid, mode="go"), dict(valid, apply=1), dict(valid, fallback="false"),
                            dict(valid, generation=False), dict(valid, routes=ROUTES),
                            {k: v for k, v in valid.items() if k != "generation"}):
                self.rejected(gw, panel, initial, invalid, 400, "invalid_options")
            self.assertEqual(request(gw, "/panel/logout", {}, panel)[0], 200)
            self.assertEqual(request(gw, API, headers=panel)[0], 401)
            self.assertEqual(request(gw, API, valid, panel)[0], 401)
            self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_overrides(self):
        for override in ("cli", "env"):
            with self.subTest(override=override), instance(override=override) as (gw, up, panel):
                state = self.status(gw, panel)
                self.assertEqual(state["override"], override)
                for apply in (False, True):
                    self.rejected(gw, panel, state, options(state, "native", apply=apply), 409, "overridden")
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_missing_binary(self):
        with instance(missing=True) as (gw, up, panel):
            state = self.status(gw, panel)
            self.assertFalse(state["go_available"])
            for mode in ("native",):
                self.rejected(gw, panel, state, options(state, mode), 409, "missing_go")
            self.chat(gw)
            self.assertEqual(up.state.snapshot()["total_calls"], 1)

    def test_legacy_empty_routes_stay_python(self):
        with sandbox("python", settings={"gateway_engine": "go", "gateway_native_routes": []}) as (gw, up):
            gw.env.pop("WB_GATEWAY_ENGINE", None)
            gw.env.pop("WB_GATEWAY_NATIVE_ROUTES", None)
            with gw:
                panel = {"X-Panel-Token": gw._panel_login(), "Origin": gw.base_url}
                state = self.status(gw, panel)
                self.assertEqual(state["running"], "python")
                self.assertEqual(state["reason"], "legacy_mode")
                self.assertEqual(state["saved"]["mode"], "python")
                self.assertEqual(state["routes"], [])
                self.assertEqual(up.state.snapshot()["total_calls"], 0)

    def test_legacy_storage(self):
        with instance(legacy=True) as (gw, up, panel):
            log = Path(gw.usage_dir) / "usage.jsonl"
            prefix = log.read_bytes()
            state = self.status(gw, panel)
            self.assertFalse(state["sqlite"])
            self.rejected(gw, panel, state, options(state, "native"), 409, "requires_sqlite")
            self.assertEqual(log.read_bytes(), prefix)
            self.chat(gw)
            self.assertFalse((log.parent / "ledger.sqlite3").exists())
            data = log.read_bytes()
            self.assertTrue(data.startswith(prefix))
            row, = data[len(prefix):].splitlines()
            self.assertEqual(json.loads(row)["outcome"], "completed")
            self.assertEqual(up.state.snapshot()["total_calls"], 1)


if __name__ == "__main__":
    unittest.main()

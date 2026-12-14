"""Local functional tests for M16-M20. No external credentials or load generator."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from contextlib import contextmanager

if __package__:
    from .test_deep_engine import DEEP, rows, PATH
    from .test_compatibility import sandbox, CHAT, MODEL, request, AUTH
else:
    from test_deep_engine import DEEP, rows, PATH
    from test_compatibility import sandbox, CHAT, MODEL, request, AUTH


def panel(gw):
    return {"Origin": gw.base_url, "X-Panel-Token": gw._panel_login()}


def ready(gw, predicate=lambda s: True):
    end = time.monotonic() + 35
    while time.monotonic() < end and gw.proc.poll() is None:
        try:
            status = gw.hybrid_status(timeout=.8)
            if status.get("independent") and not status.get("blocked") and predicate(status):
                return status
        except (OSError, RuntimeError):
            pass
        time.sleep(.1)
    raise AssertionError("resident not ready: " + Path(gw.log_path).read_text(errors="replace")[-800:])


@contextmanager
def resident():
    with sandbox("go", **DEEP) as (gw, up):
        with open(gw.log_path, "wb") as log:
            gw.proc = subprocess.Popen([sys.executable, "-X", "utf8", "-u", "wb_gateway_resident.py",
                                        "--host", gw.host, "--port", str(gw.port),
                                        "--accounts-dir", gw.acc_dir, "--usage-dir", gw.usage_dir],
                                       env=gw.env, cwd=gw.repo_dir, stdout=log, stderr=log)
            try:
                yield gw, ready(gw)
            finally:
                gw.stop(timeout=15)


class Resident(unittest.TestCase):
    def test_selftest_and_pinned_probe(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            url = "/settings/gateway/selftest"
            data = dict(realm="cn", model=MODEL, key_id="k_test_1")
            self.assertEqual(request(gw, url, data)[0], 401)
            self.assertEqual(len(rows(gw)), 0)
            auth = panel(gw)
            code, reply = request(gw, url, data, auth)
            self.assertEqual(code, 200, reply)
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(len(reply["checks"]), 5)
            self.assertEqual(len(rows(gw)), 4)
            uid = "mock-cn-acct-2"
            code, reply = request(gw, "/accounts/test", dict(uid=uid, model=MODEL), auth)
            self.assertEqual(code, 200, reply)
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(rows(gw)[-1]["account"], uid)
            self.assertEqual(gw.hybrid_status()["deep_settled"], 5)
            self.assertEqual(request(gw, url, dict(data, key_id="unknown"), auth)[1]["ok"], False)
            self.assertEqual(len(rows(gw)), 5)

    def test_response_continuation(self):
        with sandbox("go", **DEEP) as (gw, up), gw:
            path = "/v1/responses"
            for stream in (False, True):
                body = dict(model=MODEL, input="hello", stream=stream)
                code, reply = request(gw, path, body, AUTH)
                self.assertEqual(code, 200, reply)
                previous = reply[-1]["response"]["id"] if stream else reply["id"]
                code, follow = request(gw, path, dict(model=MODEL, input="continue",
                                                      previous_response_id=previous, store=False), AUTH)
                self.assertEqual(code, 200, follow)
                code, _ = request(gw, path, dict(model=MODEL, input="again",
                                                previous_response_id=follow["id"]), AUTH)
                self.assertEqual(code, 400)
            self.assertEqual(len(rows(gw)), 4)

    def test_resident(self):
        with resident() as (gw, s):
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(len(rows(gw)), 1)
            self.assertEqual(request(gw, "/health")[0], 200)
            self.assertTrue(s["management_pid"] != s["generation"])

    def test_management_restart(self):
        try:
            import psutil
        except ImportError:
            self.skipTest("requires psutil for process fault injection")
        with resident() as (gw, s):
            mgr = psutil.Process(s["management_pid"])
            self.assertEqual(mgr.ppid(), gw.proc.pid)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            mgr.kill()
            mgr.wait(5)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            after = ready(gw, lambda t: t["management_pid"] != mgr.pid)
            self.assertEqual(after["generation"], s["generation"])
            self.assertEqual(request(gw, "/health")[0], 200)
            self.assertEqual(len(rows(gw)), 2)

    def test_offline_policy_revoke(self):
        try:
            import psutil
        except ImportError:
            self.skipTest("requires psutil to pause isolated test worker")
        with resident() as (gw, status):
            mgr = psutil.Process(status["management_pid"])
            self.assertEqual(mgr.ppid(), gw.proc.pid)
            file = Path(gw.acc_dir, "settings.json")
            raw = file.read_bytes()
            mgr.suspend()
            try:
                time.sleep(11)
                self.assertEqual(request(gw, "/v1/models")[0], 401)
                code, models = request(gw, "/v1/models", headers=AUTH)
                self.assertEqual(code, 200)
                self.assertIn(MODEL, [m["id"] for m in models["data"]])
                self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
                settings = json.loads(raw)
                settings["api_keys"][0]["enabled"] = False
                file.write_text(json.dumps(settings), encoding="utf8")
                self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 503)
                self.assertEqual(len(rows(gw)), 1)
            finally:
                file.write_bytes(raw)
                mgr.resume()

    def test_go_restart(self):
        try:
            import psutil
        except ImportError:
            self.skipTest("requires psutil for process fault injection")
        with resident() as (gw, s):
            child = psutil.Process(s["generation"])
            self.assertEqual(child.ppid(), gw.proc.pid)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            child.kill()
            child.wait(5)
            after = ready(gw, lambda t: t["generation"] != child.pid)
            self.assertEqual(after["unresolved"], 0)
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual(len(rows(gw)), 2)


if __name__ == "__main__":
    unittest.main()

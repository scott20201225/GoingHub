"""Unit tests for Issue #222: CodeArts keepalive must not report success on refresh failure."""

import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import wb_codearts  # noqa: E402
import wb_scheduler  # noqa: E402


def _make_account(uid, label="", expiring_soon=True, expired=False):
    acct = mock.Mock()
    acct.uid = uid
    acct.label = label or uid
    acct.disabled = False
    acct.needs_relogin = False
    acct.proxy = ""
    acct.auth = {"cloud_dragon_token": "tok-" + uid, "refresh_token": "rt-" + uid}
    acct._refresh_lock = threading.Lock()
    acct.expiring_soon.return_value = expiring_soon
    acct.expired.return_value = expired
    acct.pool = mock.Mock()
    return acct


class CodeArtsKeepaliveFailureTests(unittest.TestCase):
    def test_proactive_window_network_error_fallback_vs_keepalive_strict(self):
        acct = _make_account("ca-net", label="acct-net", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [acct]
        net_err = wb_codearts.CodeArtsUnavailable("connection reset")

        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=net_err):
            # Ordinary chat call keeps soft fallback in proactive window.
            self.assertFalse(wb_codearts._ensure_token(acct))

            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                    mock.patch.object(wb_codearts.time, "sleep"):
                res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["uncertain"], 1)
        self.assertEqual(res["auth_rejected"], 0)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["kind"], "uncertain")
        self.assertTrue(res["errors"][0]["token_state_uncertain"])
        self.assertIn("refresh_token", res["message"])
        self.assertIn("acct-net", res["message"])

    def test_proactive_window_502_reports_uncertain_failure(self):
        acct = _make_account("ca-502", label="acct-502", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [acct]
        err = wb_codearts.CodeArtsError("HTTP 502 bad gateway", status=502)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=err), \
                mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                mock.patch.object(wb_codearts.time, "sleep"):
            res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["uncertain"], 1)
        self.assertEqual(res["errors"][0]["status"], 502)

    def test_proactive_window_auth_rejected_marks_needs_relogin(self):
        acct = _make_account("ca-auth", label="acct-auth", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [acct]
        err = wb_codearts.CodeArtsAuthError("invalid_grant: refresh_token has been used", status=400)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=err), \
                mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                mock.patch.object(wb_codearts.time, "sleep"):
            res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 0)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["auth_rejected"], 1)
        self.assertEqual(res["uncertain"], 0)
        self.assertTrue(acct.needs_relogin)
        acct.pool.note_auth_failure.assert_called_once()
        self.assertIn("拒签需重登 1 个", res["message"])

    def test_mixed_pool_counts_only_actual_refreshes_and_reports_not_ok(self):
        ok_acct = _make_account("ca-ok", label="acct-ok", expiring_soon=True, expired=False)
        bad_acct = _make_account("ca-503", label="acct-503", expiring_soon=True, expired=False)
        pool = mock.Mock()
        pool.accounts = [ok_acct, bad_acct]

        def fake_refresh(auth, proxy=""):
            if auth["refresh_token"] == "rt-ca-ok":
                return {"credentials": {"security_token": "new-tok"}, "refresh_token": "new-rt"}
            raise wb_codearts.CodeArtsError("HTTP 503 unavailable", status=503)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=fake_refresh), \
                mock.patch.object(wb_codearts, "pool_for", return_value=pool), \
                mock.patch.object(wb_codearts.time, "sleep"):
            res = wb_codearts.keepalive({"accounts_dir": d})

        self.assertFalse(res["ok"])
        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["uncertain"], 1)
        ok_acct.update_auth.assert_called_once()
        bad_acct.update_auth.assert_not_called()

    def test_scheduler_logs_error_when_codearts_keepalive_not_ok(self):
        logs = []
        fake_res = {
            "ok": False,
            "refreshed": 0,
            "failed": 1,
            "message": "已检查 1 个账号，续期 0 个，失败 1 个",
        }
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(wb_codearts, "load_config", return_value={"enabled": True}), \
                mock.patch.object(wb_codearts, "keepalive", return_value=fake_res):
            pool = mock.Mock()
            pool.dir = d
            sched = wb_scheduler.Scheduler(pool)
            sched.log = logs.append
            refreshed = sched._run_codearts_keepalive(True)

        self.assertEqual(refreshed, 0)
        self.assertTrue(any("CodeArts 自动保活异常" in line and "失败 1 个" in line for line in logs), logs)


class CodeArtsTokenSafetyTests(unittest.TestCase):
    """Regression tests for RT replay on lost responses, state.json races, and WAF/DPoP misclassification."""

    def setUp(self):
        import datetime
        import http.server
        import json
        import urllib.parse
        import wb_codearts_crypto as crypto
        self._crypto = crypto
        self._json = json
        self._datetime = datetime
        self._http_server = http.server
        self._urllib_parse = urllib.parse
        self.tmp = tempfile.TemporaryDirectory(prefix="ca-token-safety-")
        self.dir = self.tmp.name
        self.posts = []
        self.used_rt = set()
        self.mode = "drop_first"

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
                rt = (form.get("refresh_token") or [""])[0]
                outer.posts.append(rt)
                if outer.mode == "waf403":
                    raw = b"<html><body>CloudWAF Blocked</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if outer.mode == "dpop400":
                    raw = json.dumps({"error": "invalid_request", "error_description": "InvalidDPoPHeader: bad jti"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if outer.mode == "invalid400":
                    raw = json.dumps({"error": "invalid_grant", "error_msg": "refresh token has been used"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if rt not in outer.used_rt:
                    outer.used_rt.add(rt)
                    # Upstream rotated the token but connection drops before response arrives.
                    self.close_connection = True
                    try:
                        self.connection.shutdown(2)
                    except Exception:
                        pass
                    self.connection.close()
                    return
                raw = json.dumps({"error": "invalid_grant", "error_msg": "the refresh token has been used"}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()
        self.old_sts = wb_codearts.STS_HOST
        wb_codearts.STS_HOST = "http://127.0.0.1:%d" % self.srv.server_port
        wb_codearts.save_config(self.dir, {"enabled": True, "credits_auto_claim": False})

    def tearDown(self):
        wb_codearts.STS_HOST = self.old_sts
        self.srv.shutdown()
        self.srv.server_close()
        key = __import__("os").path.abspath(self.dir)
        wb_codearts._POOLS.pop(key, None)
        self.tmp.cleanup()

    def _exp(self, seconds=1200):
        dt = self._datetime.datetime.now(self._datetime.timezone.utc)
        return (dt + self._datetime.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def _seed(self, uid="u-safe", rt="rt1"):
        import os
        auth = {
            "user_id": uid, "user_name": "tester", "domain_id": "d1",
            "cloud_dragon_token": "old-sts", "access_key_id": "AK", "secret_access_key": "SK",
            "expiration": self._exp(1200), "refresh_token": rt,
            "code_verifier": "v", "client_id": wb_codearts.CLIENT_ID,
            "dpop_private_key": self._crypto.jwk_from_keypair(*self._crypto.generate_keypair()),
        }
        auth = wb_codearts.save_auth(self.dir, auth)
        pool = wb_codearts.pool_for(self.dir, trigger_auto=False)
        acct = pool.add(auth)
        self._sub = os.path.join(wb_codearts.accounts_path(self.dir), "codearts-%s.json" % uid)
        return pool, acct

    def _fresh_doc(self, uid, rt, sts="sts-new"):
        return {
            "user_id": uid, "user_name": "tester", "domain_id": "d1",
            "cloud_dragon_token": sts, "access_key_id": "AK", "secret_access_key": "SK",
            "expiration": self._exp(7200), "refresh_token": rt,
            "code_verifier": "v", "client_id": wb_codearts.CLIENT_ID,
            "dpop_private_key": self._crypto.jwk_from_keypair(*self._crypto.generate_keypair()),
        }

    def test_lost_response_not_replayed_in_non_strict(self):
        import json
        pool, acct = self._seed(rt="rt1")
        with open(self._sub, "rb") as fh:
            sig0 = fh.read()
        # 1st non-strict refresh: upstream consumed rt1, response dropped -> CodeArtsUnavailable -> False.
        self.assertFalse(wb_codearts._ensure_token(acct))
        self.assertFalse(acct.needs_relogin)
        self.assertTrue(acct.healthy())
        self.assertEqual(self.posts, ["rt1"])
        # 2nd/3rd non-strict triggers must NOT replay the same one-time rt1.
        self.assertFalse(wb_codearts._ensure_token(acct))
        self.assertFalse(wb_codearts._ensure_token(acct))
        self.assertEqual(self.posts, ["rt1"])
        self.assertFalse(acct.needs_relogin)
        with open(self._sub, "rb") as fh:
            self.assertEqual(fh.read(), sig0)
        # Control: strict keepalive on a fresh independent account with explicit invalid_grant STILL marks relogin.
        self.mode = "invalid400"
        pool2, acct2 = self._seed(uid="u-dead", rt="rt-dead")
        self.posts.clear()
        with self.assertRaises(wb_codearts.CodeArtsAuthError):
            wb_codearts._ensure_token(acct2, force=True)
        self.assertTrue(acct2.needs_relogin)

    def test_backoff_and_has_been_used_recover_from_disk(self):
        pool, acct = self._seed(uid="u-disk", rt="rt1")
        # Simulate lost response once.
        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=wb_codearts.CodeArtsUnavailable("timeout")):
            self.assertFalse(wb_codearts._ensure_token(acct))
        # Another writer rotated & saved a new token to disk while in-memory auth still has rt1.
        newer = self._fresh_doc("u-disk", "rt2", "sts-from-disk")
        wb_codearts.save_auth(self.dir, newer)
        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=AssertionError("must not call STS")):
            self.assertFalse(wb_codearts._ensure_token(acct))
        self.assertEqual(acct.auth["refresh_token"], "rt2")
        self.assertEqual(acct.auth["cloud_dragon_token"], "sts-from-disk")

        # Also on 'has been used' response: if disk already has newer RT, adopt and do not mark relogin.
        pool3, acct3 = self._seed(uid="u-disk2", rt="rtA")
        wb_codearts.save_auth(self.dir, self._fresh_doc("u-disk2", "rtB", "sts-B"))
        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=wb_codearts.CodeArtsAuthError("has been used", status=400)):
            self.assertFalse(wb_codearts._ensure_token(acct3))
        self.assertFalse(acct3.needs_relogin)
        self.assertEqual(acct3.auth["refresh_token"], "rtB")

    def test_save_state_no_stale_overwrite_and_atomic_write_unique_tmp(self):
        import os
        pool, acct = self._seed(uid="u-state", rt="rt-old")
        acct.needs_relogin = True
        acct.last_error = "old failure"
        real_write = wb_codearts._atomic_write
        t1_started = threading.Event()
        release_t1 = threading.Event()
        t2_done = threading.Event()

        def hooked(path, payload):
            if threading.current_thread().name == "t1-stale":
                t1_started.set()
                release_t1.wait(timeout=10)
            real_write(path, payload)

        def run_t1():
            pool.save_state()

        def run_t2():
            acct.update_auth({
                "user_id": "u-state", "user_name": "tester",
                "credentials": {"security_token": "sts-new", "access_key_id": "AK",
                                "secret_access_key": "SK", "expiration": self._exp(7200)},
                "refresh_token": "rt-new-oauth",
            })
            pool.save_state()
            t2_done.set()

        th1 = threading.Thread(target=run_t1, name="t1-stale")
        with mock.patch.object(wb_codearts, "_atomic_write", side_effect=hooked):
            th1.start()
            self.assertTrue(t1_started.wait(timeout=5))
            th2 = threading.Thread(target=run_t2)
            th2.start()
            # t2 must be blocked on _state_io_lock while t1 is still in _atomic_write.
            self.assertFalse(t2_done.wait(timeout=0.2))
            release_t1.set()
            th1.join(timeout=5)
            th2.join(timeout=5)
        self.assertTrue(t2_done.is_set())
        with open(os.path.join(wb_codearts.accounts_path(self.dir), "state.json"), encoding="utf-8") as fh:
            rows = json.loads(fh.read())
        row = next(r for r in rows if r["name"] == "u-state")
        self.assertFalse(row["needs_relogin"])
        self.assertFalse(acct.needs_relogin)
        self.assertEqual(row["last_error"], "")

        # STS already rotated one-time RT: even when disk write fails, memory MUST keep
        # the new rt2 (dropping it would replay consumed rt1 and brick the account).
        with mock.patch.object(wb_codearts, "save_auth", side_effect=OSError("disk full")):
            acct.update_auth({
                "user_id": "u-state", "user_name": "tester",
                "credentials": {"security_token": "sts-after-fail", "access_key_id": "AK",
                                "secret_access_key": "SK", "expiration": self._exp(7200)},
                "refresh_token": "rt-rotated-kept",
            })
        self.assertEqual(acct.auth["refresh_token"], "rt-rotated-kept")
        self.assertEqual(acct.auth["cloud_dragon_token"], "sts-after-fail")
        self.assertFalse(acct.needs_relogin)
        # And keepalive must not be interrupted by OSError on save_auth: finishes cleanly.
        with mock.patch.object(wb_codearts, "save_auth", side_effect=OSError("disk full")), \
                mock.patch.object(wb_codearts, "refresh_token_for", return_value={
                    "user_id": "u-state",
                    "credentials": {"security_token": "sts-ka", "access_key_id": "AK2",
                                    "secret_access_key": "SK2", "expiration": self._exp(7200)},
                    "refresh_token": "rt-ka-kept",
                }):
            ka_disk = wb_codearts.keepalive({"accounts_dir": self.dir})
        self.assertEqual(ka_disk["auth_rejected"], 0)
        self.assertFalse(acct.needs_relogin)

        # Concurrent unique tmp files: 8 writers x 30 iterations produce zero exceptions & valid JSON.
        target = os.path.join(self.dir, "race.json")
        errs = []

        def writer(i):
            payload = {"w": i, "data": ("v%d" % i) * (4000 * (i + 1))}
            for _ in range(30):
                try:
                    real_write(target, payload)
                except Exception as exc:
                    errs.append(exc)

        ths = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in ths:
            t.start()
        for t in ths:
            t.join(timeout=15)
        self.assertEqual(errs, [])
        with open(target, encoding="utf-8") as fh:
            final = json.loads(fh.read())
        self.assertEqual(final["data"], ("v%d" % final["w"]) * (4000 * (final["w"] + 1)))
        leftovers = [n for n in os.listdir(os.path.dirname(target)) if n.startswith("race.json") and n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_waf_dpop_and_missing_key_not_marked_relogin(self):
        import copy
        pool, acct = self._seed(uid="u-waf", rt="rt-waf")
        self.mode = "waf403"
        self.assertFalse(wb_codearts._ensure_token(acct))
        self.assertFalse(acct.needs_relogin)
        # Strict keepalive on WAF must classify as uncertain, never auth_rejected.
        ka = wb_codearts.keepalive({"accounts_dir": self.dir})
        self.assertEqual(ka["auth_rejected"], 0)
        self.assertEqual(ka["uncertain"], 1)
        self.assertFalse(acct.needs_relogin)

        pool2, acct2 = self._seed(uid="u-dpop", rt="rt-dpop")
        self.mode = "dpop400"
        with self.assertRaises(wb_codearts.CodeArtsDPoPError):
            wb_codearts._ensure_token(acct2, strict_refresh=True)
        self.assertFalse(acct2.needs_relogin)

        # DPoP errors in keepalive are kind='error' with token_state_uncertain=False
        # (must NOT be reported as '一次性 RT 可能已被上游消费' uncertain).
        ka_dpop = wb_codearts.keepalive({"accounts_dir": self.dir})
        self.assertEqual(ka_dpop["auth_rejected"], 0)
        self.assertEqual(ka_dpop["uncertain"], 0)
        self.assertTrue(ka_dpop["errors"])
        for e in ka_dpop["errors"]:
            self.assertEqual(e["kind"], "error", e)
            self.assertIs(e["token_state_uncertain"], False, e)

        # Missing DPoP private key: falls back to ephemeral keypair (one STS POST).
        # If STS rejects DPoP -> CodeArtsDPoPError, no needs_relogin, no RT uncertainty.
        pool3, acct3 = self._seed(uid="u-nokey", rt="rt-nokey")
        auth_copy = dict(acct3.auth)
        auth_copy.pop("dpop_private_key", None)
        self.posts.clear()
        with self.assertRaises(wb_codearts.CodeArtsDPoPError):
            wb_codearts.refresh_token_for(auth_copy)
        self.assertEqual(self.posts, ["rt-nokey"])
        self.assertFalse(acct3.needs_relogin)
        # If STS accepts unbound DPoP proof (no jkt binding) -> refresh succeeds via fallback.
        with mock.patch.object(wb_codearts, "request_token", return_value={
                "credentials": {"security_token": "sts-ephem", "access_key_id": "A", "secret_access_key": "B"}}) as m_req:
            tok = wb_codearts.refresh_token_for(auth_copy)
        self.assertEqual(tok["credentials"]["security_token"], "sts-ephem")
        self.assertEqual(m_req.call_count, 1)

    def test_malformed_jwk_raises_dpop_error_without_network(self):
        pool, acct = self._seed(uid="u-badjwk", rt="rt-badjwk")
        bad = dict(acct.auth)
        bad["dpop_private_key"] = {"kty": "RSA", "d": "not-ec", "x": "1", "y": "2"}
        with mock.patch.object(wb_codearts, "request_token") as m_req:
            with self.assertRaises(wb_codearts.CodeArtsDPoPError):
                wb_codearts.refresh_token_for(bad)
        m_req.assert_not_called()
        self.assertFalse(acct.needs_relogin)

    def test_no_ab_ba_deadlock_between_add_and_refresh_lock(self):
        import time as _t
        pool, acct = self._seed(uid="u-deadlock", rt="rt-dl")
        th_err = []

        def do_add():
            try:
                pool.add(self._fresh_doc("u-deadlock", "rt-new-oauth", "sts-oauth"))
            except Exception as exc:
                th_err.append(exc)

        # Main thread holds _refresh_lock while pool.add tries to run in another thread.
        # In buggy code pool.add held pool._lock while waiting for _refresh_lock, so
        # acquiring pool._lock with a timeout here would fail (AB-BA cycle).
        with acct._refresh_lock:
            th = threading.Thread(target=do_add, name="pool-add-relogin")
            th.start()
            _t.sleep(0.1)
            got = pool._lock.acquire(timeout=1.5)
            if got:
                pool._lock.release()
            self.assertTrue(got, "pool.add held pool._lock while waiting for _refresh_lock (AB-BA risk)")
        th.join(timeout=5)
        self.assertFalse(th.is_alive(), "pool.add deadlocked")
        self.assertEqual(th_err, [])
        self.assertEqual(acct.auth["refresh_token"], "rt-new-oauth")
        self.assertFalse(acct.needs_relogin)

        # Also verify note_auth_failure is called AFTER _refresh_lock released.
        lock_held_during_note = []
        orig_note = pool.note_auth_failure
        def spy_note(a, msg):
            lock_held_during_note.append(acct._refresh_lock.locked())
            return orig_note(a, msg)
        with mock.patch.object(pool, "note_auth_failure", side_effect=spy_note), \
                mock.patch.object(wb_codearts, "refresh_token_for", side_effect=wb_codearts.CodeArtsAuthError("invalid_grant", status=400)):
            with self.assertRaises(wb_codearts.CodeArtsAuthError):
                wb_codearts._ensure_token(acct, force=True)
        self.assertEqual(lock_held_during_note, [False])
        self.assertTrue(acct.needs_relogin)

    def test_adopt_disk_requires_complete_fresh_untorn_credentials(self):
        import os
        pool, acct = self._seed(uid="u-adopt", rt="rt-cur")
        prev_ref = acct.auth
        base = self._fresh_doc("u-adopt", "rt-disk", "sts-disk")

        # Partial fields + expired -> refused, memory untouched.
        partial = dict(base)
        partial.pop("secret_access_key")
        partial["expiration"] = self._exp(-3600)
        wb_codearts._atomic_write(self._sub, partial)
        self.assertFalse(wb_codearts._adopt_newer_disk_auth(acct))
        self.assertIs(acct.auth, prev_ref)
        self.assertEqual(acct.auth["refresh_token"], "rt-cur")

        # Complete but expired -> refused.
        expired_doc = dict(base)
        expired_doc["expiration"] = self._exp(-10)
        wb_codearts._atomic_write(self._sub, expired_doc)
        self.assertFalse(wb_codearts._adopt_newer_disk_auth(acct))
        self.assertIs(acct.auth, prev_ref)

        # Complete and unexpired -> atomic swap with consistent triple.
        wb_codearts._atomic_write(self._sub, base)
        self.assertTrue(wb_codearts._adopt_newer_disk_auth(acct))
        self.assertIsNot(acct.auth, prev_ref)
        self.assertEqual(acct.auth["refresh_token"], "rt-disk")
        cred = acct.credential()
        self.assertEqual(cred["security_token"], "sts-disk")
        self.assertEqual(cred["access_key_id"], "AK")

    def test_expired_token_bypasses_backoff_and_http401_403_precision(self):
        import time as _t
        pool, acct = self._seed(uid="u-expbo", rt="rt-exp")
        acct.auth = dict(acct.auth)
        acct.auth["expiration"] = self._exp(-5)  # already expired STS
        acct._refresh_uncertain_rt = "rt-exp"
        acct._refresh_uncertain_until = _t.time() + 120.0
        new_tok = {"user_id": "u-expbo", "refresh_token": "rt-exp-new",
                   "credentials": {"security_token": "sts-fresh", "access_key_id": "AKN",
                                   "secret_access_key": "SKN", "expiration": self._exp(7200)}}
        with mock.patch.object(wb_codearts, "refresh_token_for", return_value=new_tok) as m_rt:
            # Non-strict refresh must still run because old STS is expired.
            self.assertTrue(wb_codearts._ensure_token(acct))
        self.assertEqual(m_rt.call_count, 1)
        self.assertEqual(acct.auth["refresh_token"], "rt-exp-new")

        # 401 mentioning "refresh token" inside a DPoP proof error -> DPoP error, NOT AuthError.
        with mock.patch.object(wb_codearts, "_json_http", side_effect=wb_codearts.CodeArtsAuthError(
                "DPoP proof validation failed for refresh token", status=401)):
            try:
                wb_codearts.refresh_token_for(acct.auth)
                self.fail("expected DPoP error")
            except wb_codearts.CodeArtsDPoPError as e:
                self.assertFalse(isinstance(e, wb_codearts.CodeArtsAuthError))

        # 401 rate-limit text mentioning "refresh token" -> Unavailable, NOT relogin.
        with mock.patch.object(wb_codearts, "_json_http", side_effect=wb_codearts.CodeArtsAuthError(
                "rate limited on refresh token endpoint", status=401)):
            try:
                wb_codearts.refresh_token_for(acct.auth)
                self.fail("expected Unavailable")
            except wb_codearts.CodeArtsUnavailable as e:
                self.assertFalse(isinstance(e, wb_codearts.CodeArtsAuthError))

        # HTTP 403 WITH explicit invalid_grant revoked body -> still recognized as auth failure.
        with mock.patch.object(wb_codearts, "_json_http", side_effect=wb_codearts.CodeArtsAuthError(
                "invalid_grant: refresh token revoked", status=403)):
            with self.assertRaises(wb_codearts.CodeArtsAuthError):
                wb_codearts.refresh_token_for(acct.auth)

    def test_token_endpoint_5xx_records_uncertain_backoff_no_replay(self):
        pool, acct = self._seed(uid="u-5xx", rt="rt-5xx")
        err503 = wb_codearts.CodeArtsError("华为云返回 HTTP 503", status=503)
        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=err503) as m_rt:
            self.assertFalse(wb_codearts._ensure_token(acct))
            self.assertEqual(m_rt.call_count, 1)
            self.assertGreater(acct._refresh_uncertain_until, wb_codearts.time.time())
        with mock.patch.object(wb_codearts, "refresh_token_for", side_effect=AssertionError("must not replay after 503")) as m2:
            self.assertFalse(wb_codearts._ensure_token(acct))
            m2.assert_not_called()
        self.assertFalse(acct.needs_relogin)

    def test_adopt_disk_also_copies_dpop_keypair_and_verifier_binding(self):
        pool, acct = self._seed(uid="u-dpopbind", rt="rt-old1")
        new_jwk = self._crypto.jwk_from_keypair(*self._crypto.generate_keypair())
        disk_doc = self._fresh_doc("u-dpopbind", "rt-new2", "sts-new2")
        disk_doc["dpop_private_key"] = new_jwk
        disk_doc["code_verifier"] = "new-login-verifier"
        disk_doc["client_id"] = "new-client-id"
        acct.auth["proxySlot"] = "slot-keep-1"
        wb_codearts.save_auth(self.dir, dict(disk_doc))
        self.assertTrue(wb_codearts._adopt_newer_disk_auth(acct))
        self.assertEqual(acct.auth["refresh_token"], "rt-new2")
        self.assertEqual(acct.auth["dpop_private_key"], new_jwk)
        self.assertEqual(acct.auth["code_verifier"], "new-login-verifier")
        self.assertEqual(acct.auth["client_id"], "new-client-id")
        self.assertEqual(acct.auth.get("proxySlot"), "slot-keep-1")


    def test_concurrent_add_remove_never_leaves_pool_entry_with_deleted_auth_file(self):
        import os
        pool, acct = self._seed(uid="u-lifecycle", rt="rt-life")
        # Deterministic Phase-3 window simulation: patch self.accounts list check or slow save_auth in add
        # while a concurrent remove runs -> with _lifecycle_lock they serialize, so final state must be
        # either both removed (no pool entry, no auth file) or both present (pool entry AND auth file exist).
        orig_save_auth = wb_codearts.save_auth
        in_phase2 = threading.Event()

        for rnd in range(6):
            # Reset clean present account
            auth_doc = self._fresh_doc("u-life-%d" % rnd, "rt-a-%d" % rnd)
            pool.add(auth_doc)
            uid = "u-life-%d" % rnd
            in_phase2.clear()

            def slow_save_auth(ad, a):
                in_phase2.set()
                import time as _t
                _t.sleep(0.05)
                return orig_save_auth(ad, a)

            results = {}
            def do_add():
                with mock.patch.object(wb_codearts, "save_auth", side_effect=slow_save_auth):
                    pool.add(self._fresh_doc(uid, "rt-b-%d" % rnd))
                results["add"] = True

            def do_remove():
                in_phase2.wait(2.0)
                pool.remove(uid)
                results["remove"] = True

            t1 = threading.Thread(target=do_add)
            t2 = threading.Thread(target=do_remove)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertFalse(t1.is_alive() or t2.is_alive())
            self.assertEqual(results, {"add": True, "remove": True})
            in_pool = pool.get(uid) is not None
            auth_file = os.path.join(wb_codearts.accounts_path(self.dir), "codearts-%s.json" % uid)
            on_disk = os.path.exists(auth_file)
            self.assertEqual(in_pool, on_disk, "round %d: in_pool=%s but on_disk=%s (resurrection/split)" % (rnd, in_pool, on_disk))


if __name__ == "__main__":
    unittest.main()

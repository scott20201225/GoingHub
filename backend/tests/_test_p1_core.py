"""P1 regression tests for Python core/accounts/HTTP fixes.

Covers:
  1. Retired Account instances cannot clobber a re-login file or resurrect a deleted file.
  2. Credits fetch transient 401/refresh/retry failures do not permanently park a healthy account.
  3. Backup import failing after reading the request body does not re-drain the socket.
  4. WB_POOL_SCOPE=media keeps panel management routes working while blocking public text discovery.

Run with: python tests/_test_p1_core.py
"""
import email
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("wb-p1-core-")

import wb_accounts  # noqa: E402
import wb_proxy as proxy  # noqa: E402
import wb_settings  # noqa: E402


def _http_401(body=b"Unauthorized"):
    return urllib.error.HTTPError(
        "https://example.invalid/billing", 401, "Unauthorized", {}, io.BytesIO(body)
    )


class AccountRetiredSaveTests(unittest.TestCase):
    def test_stale_save_does_not_clobber_relogin_or_resurrect(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            old = wb_accounts.Account({
                "uid": "u1", "realm": "cn",
                "accessToken": "old-token", "refreshToken": "old-rt",
            })
            pool.add(old)
            new = wb_accounts.Account({
                "uid": "u1", "realm": "cn",
                "accessToken": "new-token", "refreshToken": "new-rt",
            })
            pool.add(new)
            path = new.path
            self.assertTrue(os.path.exists(path))

            # A background thread holding the old instance writes after re-login.
            old.access_token = "stale-token"
            old.save(d)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["accessToken"], "new-token")

            # Removing the account retires the old instance; stale save must not resurrect.
            self.assertTrue(pool.remove("u1"))
            self.assertFalse(os.path.exists(path))
            old.access_token = "resurrected"
            old.save(d)
            self.assertFalse(os.path.exists(path))

    def test_concurrent_stale_save_and_replacement_keeps_latest(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            old = wb_accounts.Account({
                "uid": "u2", "realm": "cn",
                "accessToken": "v0", "refreshToken": "rt0",
            })
            pool.add(old)
            stop = threading.Event()
            errors = []

            def writer():
                try:
                    i = 0
                    while not stop.is_set() and i < 80:
                        old.access_token = "stale-%d" % i
                        old.save(d)
                        i += 1
                except Exception as exc:  # pragma: no cover - failure path
                    errors.append(exc)

            t = threading.Thread(target=writer)
            t.start()
            new = wb_accounts.Account({
                "uid": "u2", "realm": "cn",
                "accessToken": "final", "refreshToken": "rt-final",
            })
            pool.add(new)
            stop.set()
            t.join(timeout=5)
            self.assertEqual(errors, [])
            with open(new.path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["accessToken"], "final")


class CreditsTransientFailureTests(unittest.TestCase):
    def _account(self):
        return wb_accounts.Account({
            "uid": "credit-u1", "realm": "cn",
            "accessToken": "at-1", "refreshToken": "rt-1",
            "expiresAt": time.time() + 3600,
        })

    def test_401_refresh_transient_failure_does_not_park_account(self):
        acc = self._account()
        acc.refresh = mock.Mock(return_value=False)
        with mock.patch.object(wb_accounts, "http_json", side_effect=_http_401()):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertFalse(acc.token_expired)
        self.assertFalse(res.get("need_relogin"))
        self.assertTrue(acc.refresh.called)

    def test_non_auth_error_containing_401_digits_does_not_refresh(self):
        acc = self._account()
        acc.refresh = mock.Mock(return_value=True)
        with mock.patch.object(wb_accounts, "http_json",
                               side_effect=RuntimeError("timeout on port 40199")):
            res = acc._fetch_credits_fallback()
        self.assertFalse(res["ok"])
        self.assertFalse(acc.token_expired)
        self.assertFalse(acc.refresh.called)

    def test_post_refresh_transient_retry_does_not_park_account(self):
        acc = self._account()

        def fake_refresh():
            acc.token_expired = False
            return True

        acc.refresh = mock.Mock(side_effect=fake_refresh)
        with mock.patch.object(wb_accounts, "http_json",
                               side_effect=[_http_401(), RuntimeError("502 bad gateway")]):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertFalse(acc.token_expired)
        self.assertFalse(res.get("need_relogin"))

    def test_post_refresh_auth_rejection_marks_relogin(self):
        acc = self._account()
        acc.refresh = mock.Mock(side_effect=lambda: (setattr(acc, "token_expired", False), True)[1])
        with mock.patch.object(wb_accounts, "http_json",
                               side_effect=[_http_401(), _http_401()]):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertTrue(acc.token_expired)
        self.assertTrue(res.get("need_relogin"))

    def test_refresh_auth_rejection_marks_relogin(self):
        acc = self._account()

        def fake_refresh():
            acc.token_expired = True
            acc.refresh_revoked = True
            acc.last_auth_error = "HTTP 401: 12153 externalRevocation"
            return False

        acc.refresh = mock.Mock(side_effect=fake_refresh)
        with mock.patch.object(wb_accounts, "http_json", side_effect=_http_401()):
            res = acc._fetch_credits_cn_detailed()
        self.assertFalse(res["ok"])
        self.assertTrue(acc.token_expired)
        self.assertTrue(res.get("need_relogin"))


class StrictRFile(object):
    """Fails if a handler tries to read the body again after it was consumed."""

    def __init__(self, data):
        self._buf = io.BytesIO(data)
        self._size = len(data)
        self.bytes_read = 0
        self.read_calls = 0

    def read(self, n=-1):
        self.read_calls += 1
        if self.bytes_read >= self._size:
            raise AssertionError("blocked reading already-consumed request body")
        chunk = self._buf.read(n)
        self.bytes_read += len(chunk)
        return chunk


class PanelRequest(proxy.Handler):
    def __init__(self, path, headers=None, command="GET", body=b"", rfile=None):
        self.path = path
        self.command = command
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        raw = "".join("%s: %s\r\n" % item for item in (headers or {}).items())
        self.headers = email.message_from_string(raw)
        self.rfile = rfile if rfile is not None else io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status = None
        self.client_address = ("127.0.0.1", 0)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def log_message(self, fmt, *args):
        pass

    def run(self):
        getattr(self, "do_" + self.command)()
        raw = self.wfile.getvalue().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        return self.status, payload, raw


class DataBackupImportBodyTests(unittest.TestCase):
    def test_corrupt_zip_import_does_not_reredrain_body(self):
        with tempfile.TemporaryDirectory() as d:
            accounts = os.path.join(d, "accounts")
            usage = os.path.join(d, "usage")
            os.makedirs(accounts, exist_ok=True)
            os.makedirs(usage, exist_ok=True)
            token = proxy.PANEL.create()
            bad_body = b"this is definitely not a zip archive"
            rfile = StrictRFile(bad_body)
            req = PanelRequest(
                "/settings/data-backup/import",
                headers={
                    "X-Panel-Token": token,
                    "Content-Type": "application/zip",
                    "Content-Length": str(len(bad_body)),
                },
                command="POST",
                rfile=rfile,
            )
            with mock.patch.multiple(proxy, ACCOUNTS_DIR=accounts, USAGE_DIR=usage):
                status, payload, _raw = req.run()
            self.assertEqual(status, 400, (status, payload))
            self.assertEqual(rfile.bytes_read, len(bad_body))
            # With _body_consumed tracked, _discard_body does not attempt a second read.
            self.assertEqual(rfile.read_calls, 1)


class MediaPoolPanelRoutesTests(unittest.TestCase):
    def _dispatch(self, path, headers=None, command="GET", body=b"", pool=None):
        req = PanelRequest(path, headers=headers, command=command, body=body)
        with mock.patch.dict(os.environ, {"WB_POOL_SCOPE": "media", "WB_PANEL_LOOPBACK_OPEN": "1"}), \
                mock.patch.multiple(
                    proxy, ACCOUNTS_DIR=_TMP.name + "/accounts",
                    POOL=pool, API_KEY=None, fetch_models=lambda realm=None: [],
                ):
            return req.run()

    def test_media_panel_usage_routes_not_blocked(self):
        headers = {"X-Panel-Token": proxy.PANEL.create()}
        for path in ("/usage/recent", "/usage/analytics", "/usage/board",
                     "/activity/history", "/usage"):
            status, payload, _raw = self._dispatch(path, headers=headers)
            err = (payload or {}).get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                self.assertNotEqual(err.get("type"), "pool_boundary",
                                    "%s blocked by pool boundary: %s" % (path, payload))
            if path != "/usage/board":
                self.assertEqual(status, 200, "%s -> %s %s" % (path, status, payload))
                if payload is not None:
                    self.assertNotIn("error", payload)

    def test_media_panel_account_post_not_blocked(self):
        pool = wb_accounts.AccountPool(_TMP.name + "/accounts", log=lambda _m: None)
        status, payload, _raw = self._dispatch(
            "/accounts/refresh",
            headers={"X-Panel-Token": proxy.PANEL.create(),
                     "Content-Type": "application/json"},
            command="POST",
            body=b"{}",
            pool=pool,
        )
        self.assertEqual(status, 200, (status, payload))

    def test_media_public_text_discovery_still_blocked(self):
        headers = {"X-Panel-Token": proxy.PANEL.create()}
        status, payload, _raw = self._dispatch("/v1/models", headers=headers)
        self.assertEqual(status, 503, (status, payload))
        self.assertEqual(payload["error"]["type"], "pool_boundary")


class ManagedLockContentionTests(unittest.TestCase):
    def test_flock_retry_waits_and_bounded_timeout(self):
        class FakeFcntl:
            LOCK_EX = 2
            LOCK_NB = 4

            def __init__(self, fail_times):
                self.fail_times = fail_times
                self.calls = 0

            def flock(self, fd, flags):
                self.calls += 1
                if self.calls <= self.fail_times:
                    raise BlockingIOError(11, "Resource temporarily unavailable")

        with mock.patch.object(wb_accounts.time, "sleep", return_value=None):
            # Contention for 3 attempts then success: returns without raising.
            f_ok = FakeFcntl(3)
            wb_accounts._acquire_managed_flock(f_ok, 123, timeout_seconds=10.0)
            self.assertEqual(f_ok.calls, 4)
            # Persistent contention beyond timeout raises BlockingIOError bounded.
            f_busy = FakeFcntl(10_000_000)
            with self.assertRaises(BlockingIOError):
                wb_accounts._acquire_managed_flock(f_busy, 123, timeout_seconds=0.01)

    def test_contention_keeps_remove_and_setters_atomic(self):
        import contextlib
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            acct = wb_accounts.Account({
                "uid": "u-lock", "realm": "cn", "enabled": True, "note": "orig",
                "accessToken": "at-1", "refreshToken": "rt-1",
            })
            pool.add(acct)
            path = acct.path
            self.assertTrue(os.path.exists(path))

            @contextlib.contextmanager
            def busy_lock(*a, **kw):
                raise BlockingIOError(11, "Resource temporarily unavailable")
                yield

            with mock.patch.object(wb_accounts, "_managed_account_lock", busy_lock), \
                    mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
                # set_enabled fails -> memory rolled back to disk value True, disk unchanged.
                with self.assertRaises(BlockingIOError):
                    pool.set_enabled("u-lock", False)
                self.assertTrue(pool.get("u-lock").enabled)
                with open(path, encoding="utf-8") as fh:
                    self.assertTrue(json.load(fh).get("enabled", True))

                # set_note fails -> memory note rolled back.
                with self.assertRaises(BlockingIOError):
                    pool.set_note("u-lock", "after")
                self.assertEqual(pool.get("u-lock").note, "orig")

                # remove fails at delete() -> account NOT retired, still in pool & on disk.
                with self.assertRaises(BlockingIOError):
                    pool.remove("u-lock")
                self.assertIsNotNone(pool.get("u-lock"))
                self.assertFalse(getattr(pool.get("u-lock"), "_retired", False))
                self.assertTrue(os.path.exists(path))

            # Lock free now: set_note works normally and persists to disk.
            self.assertEqual(pool.set_note("u-lock", "after-lock-free")["note"], "after-lock-free")
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["note"], "after-lock-free")
            # And remove works cleanly and retires instance so stale save cannot resurrect.
            self.assertTrue(pool.remove("u-lock"))
            self.assertFalse(os.path.exists(path))
            self.assertFalse(os.path.exists(path))

    def test_pool_lock_not_held_during_flock_wait(self):
        import threading
        import time as _t
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            a1 = wb_accounts.Account({"uid": "u-a1", "realm": "cn", "enabled": True,
                                      "accessToken": "at", "refreshToken": "rt"})
            a2 = wb_accounts.Account({"uid": "u-a2", "realm": "cn", "enabled": True,
                                      "accessToken": "at2", "refreshToken": "rt2"})
            pool.accounts = [a1, a2]
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": ""}):
                a1.save(d)
                a2.save(d)

            import contextlib
            entered = threading.Event()

            @contextlib.contextmanager
            def slow_lock(*a, **kw):
                entered.set()
                _t.sleep(0.4)
                yield

            # 1) remove() waiting on lock must not hold pool._lock.
            t = threading.Thread(target=lambda: pool.remove("u-a1"))
            with mock.patch.object(wb_accounts, "_managed_account_lock", slow_lock), mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
                t.start()
                self.assertTrue(entered.wait(2.0))
                t0 = _t.monotonic()
                pool.get("u-a2")
                dt = _t.monotonic() - t0
                t.join(timeout=3.0)
            self.assertLess(dt, 0.2, "pool.get was blocked during remove flock wait: %.3fs" % dt)

            # 2) set_enabled() waiting on flock during save must not hold pool._lock either.
            entered.clear()

            @contextlib.contextmanager
            def slow_flock(*a, **kw):
                entered.set()
                _t.sleep(0.4)
                yield

            with mock.patch.object(wb_accounts, "_managed_account_lock", slow_flock), mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
                t2 = threading.Thread(target=lambda: pool.set_enabled("u-a2", False))
                t2.start()
                self.assertTrue(entered.wait(2.0))
                t0 = _t.monotonic()
                pool.get("u-a2")
                pool.list() if hasattr(pool, "list") else pool.accounts
                dt2 = _t.monotonic() - t0
                t2.join(timeout=3.0)
            self.assertLess(dt2, 0.2, "pool.get blocked during set_enabled flock wait: %.3fs" % dt2)

    def test_enabled_rollback_restores_model_cooldowns_and_concurrent_writes(self):
        import contextlib
        import time as _t
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            acct = wb_accounts.Account({
                "uid": "u-mc", "realm": "cn", "enabled": True, "note": "n0",
                "accessToken": "at", "refreshToken": "rt",
            })
            pool.accounts = [acct]
            acct.save(d)
            now = _t.time()
            acct.model_cooldowns.update({"glm-capped": now + 3600})
            acct.model_cooldowns_at.update({"glm-capped": now})

            @contextlib.contextmanager
            def lock_with_concurrent_write(*a, **kw):
                # Simulate a request thread recording a fresh 429 error DURING flock wait.
                acct.last_error = "concurrent-429-during-flock-wait"
                yield

            with mock.patch.object(wb_accounts, "_managed_account_lock", lock_with_concurrent_write), \
                    mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}), \
                    mock.patch.object(wb_accounts.os, "replace", side_effect=PermissionError(13, "denied")):
                with self.assertRaises(PermissionError):
                    pool.set_enabled("u-mc", True)  # enabled=True triggers clear_error/clear_account_ban

            self.assertTrue(acct.enabled)
            self.assertEqual(acct.model_cooldowns.get("glm-capped"), now + 3600)
            self.assertEqual(acct.model_cooldowns_at.get("glm-capped"), now)
            # Concurrent write made during flock wait must NOT be overwritten by stale pre-wait snapshot.
            self.assertEqual(acct.last_error, "concurrent-429-during-flock-wait")
            # Disk file still has enabled True.
            self.assertTrue(json.load(open(acct.path, encoding="utf-8")).get("enabled"))

    def test_remove_trailing_lock_close_error_does_not_resurrect_deleted_file(self):
        import contextlib
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            acct = wb_accounts.Account({"uid": "u-del2", "realm": "cn", "enabled": True,
                                        "accessToken": "at", "refreshToken": "rt"})
            pool.accounts = [acct]
            acct.save(d)
            path = acct.path

            @contextlib.contextmanager
            def fail_after_yield(*a, **kw):
                yield
                raise OSError("simulated close failure after os.remove")

            with mock.patch.object(wb_accounts, "_managed_account_lock", fail_after_yield), \
                    mock.patch.dict(os.environ, {"WB_GO_PARENT": "1"}):
                res = pool.remove("u-del2")
            self.assertTrue(res)
            self.assertFalse(os.path.exists(path))
            self.assertIsNone(pool.get("u-del2"))
            self.assertTrue(getattr(acct, "_retired", False))
            # Stale save attempt must be a no-op, not resurrect file.
            acct.save(d)
            self.assertFalse(os.path.exists(path))

    def test_windows_sidecar_open_retries_sharing_violation_only(self):
        e32 = PermissionError(13, "sharing")
        e32.winerror = 32
        e5 = PermissionError(13, "access denied")
        e5.winerror = 5

        with mock.patch.object(wb_accounts.os, "name", "nt"), \
                mock.patch.object(wb_accounts.os, "open", side_effect=[e32, e32, 77]) as m_open, \
                mock.patch.object(wb_accounts.time, "sleep", return_value=None):
            fd = wb_accounts._open_managed_sidecar("/tmp/x.lock", 0, timeout_seconds=5.0)
            self.assertEqual(fd, 77)
            self.assertEqual(m_open.call_count, 3)

        with mock.patch.object(wb_accounts.os, "name", "nt"), \
                mock.patch.object(wb_accounts.os, "open", side_effect=e5) as m_open, \
                mock.patch.object(wb_accounts.time, "sleep", return_value=None):
            with self.assertRaises(PermissionError):
                wb_accounts._open_managed_sidecar("/tmp/x.lock", 0, timeout_seconds=5.0)
            self.assertEqual(m_open.call_count, 1)

    def test_remove_add_same_uid_serialized_no_duplicate_and_no_wrong_delete(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            old = wb_accounts.Account({"uid": "u-same", "realm": "cn", "enabled": True,
                                       "accessToken": "at-old", "refreshToken": "rt-old", "note": "old"})
            pool.accounts = [old]
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": ""}):
                old.save(d)
            path = old.path

            import contextlib
            in_delete = threading.Event()
            real_delete = old.delete
            def slow_delete():
                in_delete.set()
                import time as _t
                _t.sleep(0.25)
                return real_delete()
            old.delete = slow_delete

            new_obj = wb_accounts.Account({"uid": "u-same", "realm": "cn", "enabled": True,
                                           "accessToken": "at-new", "refreshToken": "rt-new", "note": "new-B"})
            outcomes = {}
            def do_remove():
                outcomes["remove"] = pool.remove("u-same")
            def do_add():
                in_delete.wait(2.0)
                pool.add(new_obj)
                outcomes["add"] = True

            t1 = threading.Thread(target=do_remove)
            t2 = threading.Thread(target=do_add)
            with mock.patch.dict(os.environ, {"WB_GO_PARENT": ""}):
                t1.start()
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)
            self.assertFalse(t1.is_alive() or t2.is_alive())
            self.assertEqual(outcomes.get("remove"), True)
            # new_obj added after remove completed: pool has EXACTLY ONE entry for u-same and disk matches new_obj.
            same_entries = [a for a in pool.accounts if a.uid == "u-same"]
            self.assertEqual(len(same_entries), 1)
            self.assertIs(pool.get("u-same"), new_obj)
            self.assertFalse(getattr(new_obj, "_retired", False))
            self.assertTrue(os.path.exists(path), "new account file must exist on disk")
            self.assertEqual(json.load(open(path, encoding="utf-8")).get("accessToken"), "at-new")

    def test_add_save_failure_leaves_original_in_slot_no_failed_intermediate(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda _m: None)
            e = wb_accounts.Account({"uid": "u-chain", "realm": "cn", "enabled": True,
                                     "accessToken": "at-e", "refreshToken": "rt-e", "note": "E"})
            pool.accounts = [e]
            e.save(d)

            a1 = wb_accounts.Account({"uid": "u-chain", "realm": "cn", "enabled": True,
                                      "accessToken": "at-a1", "refreshToken": "rt-a1", "note": "A1"})
            # A1 save fails -> pool must still hold E (not A1).
            real_save_a1 = a1.save
            def fail_save_a1(*args, **kw):
                raise OSError("disk fail A1")
            a1.save = fail_save_a1
            with self.assertRaises(OSError):
                pool.add(a1)
            self.assertIs(pool.get("u-chain"), e)
            self.assertIs(pool.accounts[0], e)

            # Simulate slot changed to A2 externally then A2 fails -> rollback must NOT write A1.
            # With our write-before-swap design list never gets A1 or A2 on failure at all.
            a2 = wb_accounts.Account({"uid": "u-chain", "realm": "cn", "enabled": True,
                                      "accessToken": "at-a2", "refreshToken": "rt-a2", "note": "A2"})
            a2.save = lambda *args, **kw: (_ for _ in ()).throw(OSError("disk fail A2"))
            with self.assertRaises(OSError):
                pool.add(a2)
            self.assertIs(pool.get("u-chain"), e)
            self.assertEqual(len([x for x in pool.accounts if x.uid == "u-chain"]), 1)
            self.assertEqual(json.load(open(e.path, encoding="utf-8"))["accessToken"], "at-e")


if __name__ == "__main__":
    unittest.main()

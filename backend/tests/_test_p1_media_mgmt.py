# -*- coding: utf-8 -*-
"""Regression tests for Batch 6 media/management P1 fixes."""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from _isolated_dirs import isolated_data_dirs

_TMP = isolated_data_dirs("wb-p1-media-mgmt-")

import wb_codearts as C
import wb_management_providers as MP
import wb_media as M
import wb_media_client as MC
import wb_media_tasks as T
import wb_proxy as P
import wb_raccoon as R


class FakeAccount(object):
    realm = "cn"
    product = "workbuddy"
    uid = "u-media"
    access_token = "tok"
    proxy = ""
    enterprise_id = ""

    def chat_base_url(self):
        return "https://copilot.tencent.com"

    def headers(self, purpose="chat", **kwargs):
        return {"Authorization": "Bearer tok"}


class FakeResponse(object):
    def __init__(self, body=b"", headers=None, status=200):
        self._body = body
        self._pos = 0
        self.headers = headers or {"Content-Type": "image/png"}
        self.status = status

    def read(self, amount=None):
        if amount is None or amount < 0:
            data = self._body[self._pos:]
            self._pos = len(self._body)
            return data
        data = self._body[self._pos:self._pos + amount]
        self._pos += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeUrlopen(object):
    def __init__(self, payload):
        self.payload = payload

    def __call__(self, request, timeout=30, proxy=""):
        return FakeResponse(self.payload)


class DownloadVideoTests(unittest.TestCase):
    def test_same_second_same_index_downloads_do_not_collide(self):
        with tempfile.TemporaryDirectory(prefix="wb-p1-dl-") as dest:
            with mock.patch.object(MC, "_safe_stamp", return_value="20260101-000000"), \
                    mock.patch.object(MC.wb_accounts, "urlopen", FakeUrlopen(b"ONE")), \
                    mock.patch.object(MC.wb_go_outbound, "active", return_value=False):
                first = MC.download_video(
                    FakeAccount(), "https://cos/a.mp4", dest, index=0, task_id="vid_a")
            with mock.patch.object(MC, "_safe_stamp", return_value="20260101-000000"), \
                    mock.patch.object(MC.wb_accounts, "urlopen", FakeUrlopen(b"TWO")), \
                    mock.patch.object(MC.wb_go_outbound, "active", return_value=False):
                second = MC.download_video(
                    FakeAccount(), "https://cos/b.mp4", dest, index=0, task_id="vid_b")
            self.assertNotEqual(first, second)
            self.assertIn("vid_a", os.path.basename(first))
            self.assertIn("vid_b", os.path.basename(second))
            self.assertTrue(first.endswith("-0.mp4"))
            with open(first, "rb") as fh:
                self.assertEqual(fh.read(), b"ONE")
            with open(second, "rb") as fh:
                self.assertEqual(fh.read(), b"TWO")
            self.assertFalse([n for n in os.listdir(dest) if n.endswith(".part")])


class MediaInputSSRFTests(unittest.TestCase):
    PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 32

    def test_cgnat_metadata_addresses_are_not_public(self):
        self.assertFalse(MC.is_public_ip("100.64.0.1"))
        self.assertFalse(MC.is_public_ip("100.100.100.200"))
        self.assertTrue(MC.is_public_ip("8.8.8.8"))
        with self.assertRaises(M.MediaError) as caught:
            MC.assert_public_url("http://100.100.100.200/latest/meta-data")
        self.assertEqual(caught.exception.code, "INVALID_ARGS")

    def test_input_image_pins_validated_ip_and_resolves_once(self):
        calls = []

        def fake_gai(host, port=None, *args, **kwargs):
            calls.append((host, port))
            if len(calls) == 1:
                return [(2, 1, 6, "", ("93.184.216.34", port or 443))]
            return [(2, 1, 6, "", ("127.0.0.1", port or 443))]

        opener = mock.MagicMock()
        opener.open.return_value = FakeResponse(self.PNG)
        with mock.patch.object(MC.socket, "getaddrinfo", side_effect=fake_gai), \
                mock.patch.object(MC, "_no_redirect_opener", return_value=opener) as mk_opener, \
                mock.patch.object(MC.wb_go_outbound, "urlopen",
                                  side_effect=lambda req, **kw: kw["fallback"]()):
            out = MC.resolve_input_image("https://img.example/a.png")
        self.assertTrue(out.startswith("data:image/png;base64,"))
        self.assertEqual(len(calls), 1)
        mk_opener.assert_called_once_with("img.example", 443, "93.184.216.34")

    def test_input_image_uses_go_outbound_when_available(self):
        opener = mock.MagicMock()
        opener.open.side_effect = AssertionError("fallback should not run")
        fake_resp = FakeResponse(self.PNG)
        seen = {}

        def fake_go(req, **kw):
            seen.update(kw)
            return fake_resp

        with mock.patch.object(MC.socket, "getaddrinfo",
                               return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]), \
                mock.patch.object(MC, "_no_redirect_opener", return_value=opener), \
                mock.patch.object(MC.wb_go_outbound, "urlopen", side_effect=fake_go):
            out = MC.resolve_input_image("https://img.example/b.png")
        self.assertTrue(out.startswith("data:image/png;base64,"))
        self.assertEqual(seen.get("kind"), "media")
        self.assertEqual(seen.get("proxy"), "")
        self.assertTrue(callable(seen.get("fallback")))
        opener.open.assert_not_called()


class _FakeMediaClient(object):
    pass


def _make_store(store_dir, submitter=None, concurrency=1):
    store = T.MediaTaskStore(
        out_dir=store_dir, workers=1, concurrency=concurrency,
        client=_FakeMediaClient(), resolve_account=lambda uid: None,
        autostart=False)
    if submitter is not None:
        store.set_submitter(submitter)
    return store


PARAMS = {"seconds": 5, "resolution": "720P", "aspect_ratio": "16:9",
          "enable_audio": True, "image_to_video": False, "warnings": []}
BODY = {"prompt": "x", "model": "m", "seconds": 5}


class MediaTaskPumpTests(unittest.TestCase):
    def test_concurrent_pumps_do_not_overshoot_concurrency_cap(self):
        with tempfile.TemporaryDirectory(prefix="wb-p1-pump-") as tmp:
            entered = threading.Event()
            release = threading.Event()
            calls = []

            def submitter(task):
                calls.append(task["id"])
                entered.set()
                release.wait(3.0)
                return {"upstream_id": "up-" + task["id"], "account": "u-1"}

            store = _make_store(tmp, submitter=submitter, concurrency=1)
            try:
                for _ in range(4):
                    store.create_pending("m", PARAMS, BODY)
                threads = [threading.Thread(target=store._pump) for _ in range(4)]
                for thread in threads:
                    thread.start()
                self.assertTrue(entered.wait(2.0))
                time.sleep(0.1)
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(store.active_count(), 1)
                release.set()
                for thread in threads:
                    thread.join(3.0)
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(store.waiting_count(), 3)
            finally:
                release.set()
                store.stop()

    def test_active_and_busy_include_submitting_tasks(self):
        with tempfile.TemporaryDirectory(prefix="wb-p1-pump2-") as tmp:
            store = _make_store(tmp, submitter=None)
            try:
                task = store.create_pending("m", PARAMS, BODY)
                with store._lock:
                    store._tasks[task["id"]]["status"] = "submitting"
                    store._tasks[task["id"]]["account"] = "u-9"
                self.assertEqual(store.active_count(), 1)
                self.assertEqual(store.busy_accounts(), {"u-9"})
            finally:
                store.stop()

    def _pump_with_error(self, exc):
        with tempfile.TemporaryDirectory(prefix="wb-p1-pump3-") as tmp:
            def submitter(task):
                raise exc

            store = _make_store(tmp, submitter=submitter)
            try:
                task = store.create_pending("m", PARAMS, BODY)
                store._pump()
                return store.get(task["id"]), store.active_count()
            finally:
                store.stop()

    def test_pump_only_marks_clear_pre_submit_rejections_rejected(self):
        for code in ("REJECTED", "INVALID_ARGS"):
            row, active = self._pump_with_error(M.MediaError(code, "bad args"))
            self.assertEqual(row["status"], "rejected", (code, row))
            self.assertEqual(active, 0)

    def test_pump_marks_ambiguous_or_auth_errors_failed_not_rejected(self):
        for exc in (
                M.MediaError("UPSTREAM", "HTTP 504 timeout"),
                M.MediaError("AUTH", "401 unauthorized"),
                M.MediaError("NO_CREDIT", "no credit"),
                M.MediaError("RATE_LIMIT", "429 rate limit"),
                RuntimeError("boom")):
            if getattr(exc, "code", "") == "RATE_LIMIT":
                continue  # covered by requeue test below
            row, active = self._pump_with_error(exc)
            self.assertNotEqual(row["status"], "rejected", (exc, row))
            self.assertEqual(row["status"], "failed", (exc, row))
            self.assertEqual(active, 0)

    def test_pump_requeues_transient_no_account_and_rate_limit_errors(self):
        for exc in (
                M.MediaError("RATE_LIMIT", "429 rate limit"),
                M.MediaError("UPSTREAM", "没有可用账号跑这次生视频"),
                M.MediaError("NO_ACCOUNT", "no available account")):
            with tempfile.TemporaryDirectory(prefix="wb-p1-pump4-") as tmp:
                def submitter(task):
                    raise exc

                store = _make_store(tmp, submitter=submitter)
                try:
                    task = store.create_pending("m", PARAMS, BODY)
                    store._pump()
                    row = store.get(task["id"])
                    self.assertEqual(row["status"], "waiting", (exc, row))
                    self.assertIn(task["id"], store._waiting_bodies)
                    self.assertEqual(store.active_count(), 0)
                finally:
                    store.stop()


class _PanelHandler(object):
    def __init__(self):
        self.sent = None

    def _panel_ok(self):
        return True

    def _json(self, status, payload):
        self.sent = ("json", status, payload)
        return status, payload

    def _error(self, status, message, kind=""):
        self.sent = ("error", status, message)
        return status, message


class BulkUidsTests(unittest.TestCase):
    def test_raccoon_http_routes_reject_bad_or_empty_uids(self):
        cfg = {"enabled": True, "accounts_dir": _TMP.name}
        paths = (
            "/raccoon/accounts/set-all",
            "/raccoon/accounts/clear-cooldown",
            "/raccoon/accounts/checkin",
            "/raccoon/keepalive",
            "/raccoon/credits/refresh",
            "/raccoon/accounts/test-all",
            "/raccoon/accounts/auto-assign-slots",
        )
        with mock.patch.object(R, "load_config", return_value=cfg), \
                mock.patch.object(R, "configured_config", return_value=True):
            for path in paths:
                for bad in ([], "abc", {"a": 1}):
                    handler = _PanelHandler()
                    status, _ = MP.raccoon(P, handler, path, {"uids": bad})
                    self.assertEqual(status, 400, (path, bad, handler.sent))
                    self.assertEqual(handler.sent[0], "error")

    def test_raccoon_http_omitted_uids_means_all_but_explicit_list_is_scoped(self):
        cfg = {"enabled": True, "accounts_dir": _TMP.name}
        calls = []
        fake_pool = mock.Mock(accounts=[])
        with mock.patch.object(R, "load_config", return_value=cfg), \
                mock.patch.object(R, "configured_config", return_value=True), \
                mock.patch.object(R, "pool_for", return_value=fake_pool), \
                mock.patch.object(R, "invalidate_overview", return_value=None), \
                mock.patch.object(R, "set_all",
                                  side_effect=lambda c, e, **kw: calls.append(("set_all", kw)) or {"ok": True}), \
                mock.patch.object(R, "keepalive",
                                  side_effect=lambda c, **kw: calls.append(("keepalive", kw)) or {"ok": True}):
            h = _PanelHandler()
            status, _ = MP.raccoon(P, h, "/raccoon/accounts/set-all", {"enabled": False})
            self.assertEqual(status, 200, h.sent)
            self.assertEqual(calls[-1], ("set_all", {"uids": None, "group": None, "reason": ""}))
            h = _PanelHandler()
            status, _ = MP.raccoon(P, h, "/raccoon/accounts/set-all",
                                   {"enabled": False, "uids": ["u1"]})
            self.assertEqual(status, 200, h.sent)
            self.assertEqual(calls[-1][1]["uids"], ["u1"])
            h = _PanelHandler()
            status, _ = MP.raccoon(P, h, "/raccoon/keepalive", {})
            self.assertEqual(status, 200, h.sent)
            self.assertEqual(calls[-1], ("keepalive", {"uids": None}))

    def test_codearts_checkin_route_and_backend_uids_validation(self):
        cfg = {"enabled": True, "accounts_dir": _TMP.name}
        seen = []
        with mock.patch.object(C, "load_config", return_value=cfg), \
                mock.patch.object(C, "configured_config", return_value=True), \
                mock.patch.object(C, "invalidate_overview", return_value=None), \
                mock.patch.object(C, "checkin",
                                  side_effect=lambda c, uid, uids=None: seen.append((uid, uids)) or {"ok": True}):
            for bad in ([], "abc"):
                h = _PanelHandler()
                status, _ = MP.codearts(P, h, "/codearts/accounts/checkin", {"uids": bad})
                self.assertEqual(status, 400, (bad, h.sent))
            h = _PanelHandler()
            status, _ = MP.codearts(P, h, "/codearts/accounts/checkin", {})
            self.assertEqual(status, 200, h.sent)
            self.assertEqual(seen[-1], ("", None))
            h = _PanelHandler()
            status, _ = MP.codearts(P, h, "/codearts/accounts/checkin", {"uids": ["ca-1"]})
            self.assertEqual(status, 200, h.sent)
            self.assertEqual(seen[-1], ("", ["ca-1"]))

    def test_backend_empty_uids_is_noop_and_non_list_rejected(self):
        acct = mock.Mock(uid="u-1", disabled=False, tasks_enabled=True)
        pool = mock.Mock(accounts=[acct])
        pool.enable.return_value = True
        pool.disable.return_value = True
        with mock.patch.object(R, "pool_for", return_value=pool), \
                mock.patch.object(R, "invalidate_overview", return_value=None):
            res = R.set_all({"accounts_dir": _TMP.name}, False, uids=[])
            self.assertEqual(res["updated"], 0)
            pool.disable.assert_not_called()
            with self.assertRaises(R.RaccoonBadRequest):
                R.set_all({"accounts_dir": _TMP.name}, False, uids="abc")
        with mock.patch.object(C, "pool_for", return_value=pool):
            res = C._checkin({"accounts_dir": _TMP.name}, uids=[])
            self.assertEqual(res["results"], [])
            with self.assertRaises(C.CodeArtsBadRequest):
                C._checkin({"accounts_dir": _TMP.name}, uids="abc")


if __name__ == "__main__":
    unittest.main()

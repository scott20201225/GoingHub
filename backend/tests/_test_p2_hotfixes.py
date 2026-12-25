# -*- coding: utf-8 -*-
"""Regression tests for the prioritized v2.8.8 hotfix batch."""
import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.client import HTTPMessage
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

from _isolated_dirs import isolated_data_dirs  # noqa: E402

_TMP = isolated_data_dirs("p2_hotfixes")

import wb_accounts  # noqa: E402
import wb_classic_catalog  # noqa: E402
import wb_classic_limits  # noqa: E402
import wb_classic_probe  # noqa: E402
import wb_gateway_native  # noqa: E402
import wb_management_accounts  # noqa: E402
import wb_management_pool  # noqa: E402
import wb_media  # noqa: E402
import wb_media_client  # noqa: E402
import wb_media_tasks  # noqa: E402
import wb_pricing  # noqa: E402
import wb_proxy  # noqa: E402


def _fake_jwt(uid):
    def _enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).rstrip(b"=").decode("ascii")
    return "%s.%s.sig" % (_enc({"alg": "none"}), _enc({"sub": uid, "exp": 4000000000}))


def _make_acct(uid="u-hot-1", realm="intl", **extra):
    data = {
        "uid": uid,
        "nickname": uid,
        "realm": realm,
        "domain": "www.workbuddy.ai" if realm == "intl" else "copilot.tencent.com",
        "accessToken": _fake_jwt(uid),
    }
    data.update(extra)
    return wb_accounts.Account(data)


class ImportDefaultDisabledTests(unittest.TestCase):
    def test_import_rows_default_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda m: None)
            rep = pool.import_rows(
                [{"uid": "u-dis-1", "accessToken": _fake_jwt("u-dis-1"), "realm": "intl"}],
                default_disabled=True,
            )
            self.assertEqual(rep["added"], ["u-dis-1"])
            acc = pool.get("u-dis-1")
            self.assertFalse(acc.enabled)
            self.assertFalse(acc.tasks_enabled)

            rep2 = pool.import_rows(
                [{"uid": "u-en-1", "accessToken": _fake_jwt("u-en-1"), "realm": "intl"}],
                default_disabled=False,
            )
            self.assertEqual(rep2["added"], ["u-en-1"])
            acc2 = pool.get("u-en-1")
            self.assertTrue(acc2.enabled)
            self.assertTrue(acc2.tasks_enabled)

    def test_accounts_import_validates_default_disabled_bool(self):
        with tempfile.TemporaryDirectory() as d:
            fake_app = mock.Mock()
            fake_app.POOL = wb_accounts.AccountPool(d, log=lambda m: None)
            fake_app.account_views = lambda: []
            fake_app.log = lambda *a, **k: None
            with self.assertRaises(wb_management_accounts.AccountRequestError) as ctx:
                wb_management_accounts.accounts_import(
                    fake_app,
                    {"data": [{"uid": "u-b", "accessToken": _fake_jwt("u-b")}], "defaultDisabled": "false"},
                )
            self.assertEqual(ctx.exception.args[0], 400)
            res = wb_management_accounts.accounts_import(
                fake_app,
                {"data": [{"uid": "u-b", "accessToken": _fake_jwt("u-b"), "realm": "intl"}], "defaultDisabled": True},
            )
            self.assertEqual(res["result"]["added"], ["u-b"])
            self.assertFalse(fake_app.POOL.get("u-b").enabled)


class NativePenaltyTests(unittest.TestCase):
    def _make_lease(self, acc):
        owner = mock.Mock()
        owner.p = wb_proxy
        lease = wb_gateway_native.Lease(
            owner,
            {"request_id": "req-1", "body": {"model": "deepseek-v4.1-flash", "stream": False}},
            "chat",
        )
        lease.account = acc
        lease.model = "deepseek-v4.1-flash"
        lease.attempt = "att-1"
        lease.seen = {acc.uid}
        lease.session_key = ""
        lease.handler = mock.Mock()
        lease.handler.key_entry = None
        lease.payload = {"model": "deepseek-v4.1-flash", "messages": []}
        return lease

    def test_native_11140_restricts_and_dedupes_per_attempt(self):
        acc = _make_acct("u-nat-ban", "intl")
        lease = self._make_lease(acc)
        msg = {
            "attempt_id": "att-1",
            "http_status": 403,
            "error_code": 11140,
            "error_detail": '{"code":11140,"msg":"banned"}',
        }
        with mock.patch.object(wb_proxy, "_persist_restriction") as m_save, \
             mock.patch.object(wb_proxy, "note_account_restriction") as m_note:
            self.assertEqual(lease._note_attempt_failure(msg), "restricted")
            self.assertIsNone(lease._note_attempt_failure(msg))
        self.assertTrue(acc.account_banned)
        self.assertFalse(acc.enabled)
        self.assertEqual(m_save.call_count, 1)
        self.assertEqual(m_note.call_count, 1)

    def test_native_6004_sets_model_cap_and_cooldown(self):
        acc = _make_acct("u-nat-6004", "intl")
        lease = self._make_lease(acc)
        future = int(time.time()) + 3600
        msg = {
            "attempt_id": "att-2",
            "http_status": 429,
            "error_code": 6004,
            "reset_at": future,
            "error_detail": '{"code":6004,"msg":"usage exceeds frequency limit"}',
        }
        with mock.patch.object(wb_proxy, "schedule_window_probe") as m_probe, \
             mock.patch.object(wb_proxy, "note_limit_event") as m_lim, \
             mock.patch.object(wb_proxy, "_save_account_caps") as m_cap:
            self.assertEqual(lease._note_attempt_failure(msg), "model_rate")
        self.assertGreaterEqual(acc.model_cooldowns.get("deepseek-v4.1-flash", 0), future - 1)
        self.assertIn("deepseek-v4.1-flash", acc.model_caps)
        self.assertEqual(m_probe.call_count, 1)
        self.assertEqual(m_lim.call_count, 1)
        self.assertEqual(m_cap.call_count, 1)

    def test_native_14017_activates_trial_and_retries_same_account(self):
        acc = _make_acct("u-nat-14017", "intl")
        lease = self._make_lease(acc)
        msg = {
            "attempt_id": "att-3",
            "first_content_emitted": False,
            "first_chunk_emitted": False,
            "http_status": 429,
            "error_code": 14017,
            "error_detail": '{"code":14017}',
        }
        fake_plan = {"decision": "native", "attempt_id": "att-4"}

        def fake_open(*args, **kwargs):
            self.assertNotIn(acc.uid, kwargs.get("extra_exclude", set()))
            raise wb_gateway_native._Decision(fake_plan)

        with mock.patch.object(wb_accounts, "activate_intl_trial", return_value={"activated": True}) as m_act, \
             mock.patch.object(wb_proxy, "open_upstream", side_effect=fake_open):
            self.assertEqual(lease.retry(msg), fake_plan)
        self.assertEqual(m_act.call_count, 1)

    def test_native_5xx_safe_retry_false_stops_without_failover(self):
        acc = _make_acct("u-nat-500", "intl")
        lease = self._make_lease(acc)
        msg = {
            "attempt_id": "att-5",
            "first_content_emitted": False,
            "first_chunk_emitted": False,
            "http_status": 500,
            "safe_retry": False,
            "error_detail": '{"choices":[]}',
        }
        with mock.patch.object(wb_proxy, "open_upstream") as m_open:
            self.assertEqual(lease.retry(msg), {"decision": "stop"})
        self.assertEqual(m_open.call_count, 0)
        self.assertGreaterEqual(acc.fails, 1)


class AccountPoolConcurrencyTests(unittest.TestCase):
    def test_expiry_pick_log_thread_safe(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda m: None)
            now = time.time()
            future_end = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now + 2 * 86400))
            a1 = _make_acct("u-exp-a", "intl")
            a2 = _make_acct("u-exp-b", "intl")
            for a in (a1, a2):
                a.expiring_window_days = 7
                a.expiring_share_cap = 60
                a.credits = {"remain": 100, "packages": [{"remain": 100, "cycle_end_time": future_end, "days_left": 2.0}]}
                a.ready = lambda model=None: True
            pool.accounts = [a1, a2]
            pool._expiry_pick_log = [(now - 120, a1.uid) for _ in range(50)]
            errors = []

            def worker():
                try:
                    for _ in range(40):
                        pool._pick_expiring_first(pool.accounts, set(), None)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])

    def test_to_dict_copies_credits_and_model_caps(self):
        acc = _make_acct("u-copy-1", "intl")
        acc.credits = {"remain": 50, "packages": [{"remain": 50}]}
        acc.model_caps = {"m1": {"at": 1.0, "reset": 2.0}}
        snap = acc.to_dict()
        snap["credits"]["packages"][0]["remain"] = 0
        self.assertEqual(acc.credits["packages"][0]["remain"], 50)

        errors = []
        stop = threading.Event()

        def mutator():
            i = 0
            while not stop.is_set():
                with acc._throttle_lock:
                    acc.model_caps["k%d" % (i % 20)] = {"at": 1.0, "reset": float(i)}
                    acc.model_caps.pop("k%d" % ((i + 10) % 20), None)
                i += 1

        def reader():
            try:
                for _ in range(200):
                    acc.to_dict()
            except Exception as exc:
                errors.append(exc)
            finally:
                stop.set()

        tm = threading.Thread(target=mutator)
        tr = threading.Thread(target=reader)
        tm.start()
        tr.start()
        tr.join()
        tm.join()
        self.assertEqual(errors, [])

    def test_session_affinity_strictly_bounded(self):
        aff = wb_accounts.SessionAffinity(ttl=3600, max_entries=5, history=2)
        for i in range(20):
            aff.bind("k-%d" % i, "u-%d" % i)
            self.assertLessEqual(len(aff.bindings), 5)


class RateLimitParsingAndProbeTests(unittest.TestCase):
    def test_json_reset_at_seconds_millis_and_extra(self):
        ts = 1798124706
        self.assertEqual(wb_classic_limits.parse_rate_limit_reset(json.dumps({"resetAt": ts})), ts)
        self.assertEqual(wb_classic_limits.parse_rate_limit_reset(json.dumps({"reset_at": ts * 1000})), ts)
        self.assertEqual(wb_classic_limits.parse_rate_limit_reset(json.dumps({"extra": {"resetAt": ts}})), ts)

    def test_parse_retry_after_numeric_seconds(self):
        h = HTTPMessage()
        h["Retry-After"] = "120"
        self.assertEqual(wb_classic_limits.parse_retry_after(h, now=1000.0), 1120.0)
        h2 = HTTPMessage()
        h2["Retry-After"] = "bad"
        self.assertIsNone(wb_classic_limits.parse_retry_after(h2, now=1000.0))

    def test_probe_429_uses_upstream_model_and_never_cools_account(self):
        acc = _make_acct("u-probe-429", "intl")
        err = urllib.error.HTTPError(
            "https://example.invalid/chat", 429, "Too Many Requests",
            {"Retry-After": "90"},
            fp=None,
        )
        with mock.patch.object(wb_classic_probe.wb_go_outbound, "urlopen", side_effect=err), \
             mock.patch.object(wb_proxy, "read_http_error", return_value=b'{"msg":"rate limited"}'), \
             mock.patch.object(wb_proxy, "intl_model_alias", return_value="deepseek-v4.1-flash-sg"), \
             mock.patch.object(wb_proxy, "schedule_window_probe") as m_sched, \
             mock.patch.object(wb_proxy, "note_limit_event") as m_lim:
            row = wb_classic_probe.probe_account(acc, model=None)
        self.assertFalse(row["ok"])
        self.assertEqual(acc.cooldown_until, 0)
        self.assertIn("deepseek-v4.1-flash-sg", acc.model_cooldowns)
        self.assertNotIn(None, acc.model_cap_marks)
        self.assertEqual(m_sched.call_args[0][1], "deepseek-v4.1-flash-sg")
        self.assertEqual(m_lim.call_args[0][1], "deepseek-v4.1-flash-sg")


class MediaReliabilityTests(unittest.TestCase):
    def test_submitting_persisted_and_reloaded_as_lost(self):
        with tempfile.TemporaryDirectory() as d:
            gate = threading.Event()
            entered = threading.Event()

            def blocker(task):
                entered.set()
                gate.wait(5)
                return {"upstream_id": "up-1"}

            store = wb_media_tasks.MediaTaskStore(d, client=mock.Mock(), concurrency=1, autostart=False)
            store.set_submitter(blocker)
            t = store.create_pending(model="vid", params={}, body={"prompt": "hi"}, realm="intl")
            th = threading.Thread(target=store._pump)
            th.start()
            self.assertTrue(entered.wait(2))
            store.reserve_submitting_account(t["id"], "u-vid-1")

            reloaded = wb_media_tasks.MediaTaskStore(d, client=mock.Mock(), concurrency=1, autostart=False)
            row = reloaded.get(t["id"])
            gate.set()
            th.join(2)
            self.assertEqual(row["status"], "lost")
            self.assertEqual(row["account"], "u-vid-1")
            self.assertIn("扣费", row["error"])

    def test_poll_video_task_retries_transient_errors(self):
        seq = [
            wb_media.MediaError("UPSTREAM", "503", status=503),
            wb_media.MediaError("RATE_LIMIT", "429", status=429),
            {"data": {"status": "completed", "data": [{"url": "https://example.invalid/a.mp4"}]}},
        ]

        def fake_post(*a, **k):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch.object(wb_media_client, "_post", side_effect=fake_post):
            out = wb_media_client.poll_video_task(_make_acct(), "up-1", interval=0, timeout=10, sleep=lambda s: None)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["videos"], ["https://example.invalid/a.mp4"])

        with mock.patch.object(wb_media_client, "_post", side_effect=wb_media.MediaError("AUTH", "401", status=401)):
            with self.assertRaises(wb_media.MediaError) as ctx:
                wb_media_client.poll_video_task(_make_acct(), "up-1", interval=0, timeout=10, sleep=lambda s: None)
            self.assertEqual(ctx.exception.code, "AUTH")


class CatalogCacheAndManagementTests(unittest.TestCase):
    def test_cached_live_sources_avoids_repeated_remote_fetch(self):
        wb_classic_catalog._live_sources_cache.clear()
        orig_cache = dict(wb_proxy._models_cache)
        orig_meta = dict(wb_proxy._catalog_meta)
        try:
            wb_proxy._models_cache["intl"] = {"at": time.time(), "data": [{"id": "glm-5.3-flash"}]}
            wb_proxy._catalog_meta["intl"] = {"source": "remote"}
            with mock.patch.object(wb_classic_catalog, "curated_live_sources") as m_curated:
                wb_proxy.curated_live_sources = wb_classic_catalog.curated_live_sources
                wb_proxy.read_cached_remote_catalog = wb_classic_catalog.read_cached_remote_catalog
                wb_proxy.fetch_remote_product_config = wb_classic_catalog.fetch_remote_product_config
                entries, extras, src = wb_classic_catalog.cached_live_sources("intl")
            self.assertEqual(m_curated.call_count, 0)
            self.assertEqual(entries[0][0], "glm-5.3-flash")
            self.assertTrue(extras)
            self.assertEqual(src, "remote")
        finally:
            wb_proxy._models_cache.clear()
            wb_proxy._models_cache.update(orig_cache)
            wb_proxy._catalog_meta.clear()
            wb_proxy._catalog_meta.update(orig_meta)
            wb_classic_catalog._live_sources_cache.clear()

    def test_persist_remote_catalog_concurrent_writes(self):
        with tempfile.TemporaryDirectory() as d:
            errors = []
            with mock.patch.object(wb_proxy, "CATALOG_CACHE_DIR", d):
                def writer(n):
                    try:
                        for i in range(10):
                            wb_classic_catalog.persist_remote_catalog("intl", {"n": n, "i": i})
                    except Exception as exc:
                        errors.append(exc)
                ts = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
            self.assertEqual(errors, [])
            with open(os.path.join(d, "product-config-intl.json"), encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("n", data)

    def test_single_uid_checkin_blocks_banned_and_revoked(self):
        with tempfile.TemporaryDirectory() as d:
            pool = wb_accounts.AccountPool(d, log=lambda m: None)
            banned = _make_acct("u-ban", "cn")
            banned.account_banned = True
            banned.checkin = mock.Mock(return_value={"ok": True})
            revoked = _make_acct("u-rev", "cn")
            revoked.refresh_revoked = True
            revoked.last_auth_error = "invalid_grant"
            revoked.checkin = mock.Mock(return_value={"ok": True})
            pool.accounts = [banned, revoked]
            fake_app = mock.Mock()
            fake_app.POOL = pool
            fake_app.invalidate_tasks_cache = lambda: None
            fake_app.add_log_entry = lambda *a, **k: None
            r1 = wb_management_accounts.accounts_checkin(fake_app, {"uid": "u-ban", "realm": "cn"})
            with mock.patch.object(
                wb_accounts.Account, "refresh_revocation_confirmed",
                new_callable=mock.PropertyMock, return_value=True,
            ):
                r2 = wb_management_accounts.accounts_checkin(fake_app, {"uid": "u-rev", "realm": "cn"})
            self.assertFalse(banned.checkin.called)
            self.assertFalse(revoked.checkin.called)
            self.assertTrue(r1["results"][0]["skipped"])
            self.assertTrue(r2["results"][0]["skipped"])

    def test_save_task_progress_concurrent_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "task-progress.json")
            errors = []
            with mock.patch.object(wb_proxy, "task_progress_path", return_value=path):
                def writer(k):
                    try:
                        for i in range(15):
                            with wb_proxy._tasks_progress_lock:
                                wb_proxy._tasks_progress_cache["u-%d" % k] = {
                                    "done": i, "total": 20, "at": time.time()
                                }
                            wb_management_pool.save_task_progress()
                    except Exception as exc:
                        errors.append(exc)
                ts = [threading.Thread(target=writer, args=(k,)) for k in range(4)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
            self.assertEqual(errors, [])
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertIn("items", data)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Rotation preserves the logical ledger, its indexes, and existing counters."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

with tempfile.TemporaryDirectory(prefix="usage-segments-import-") as startup:
    with patch.dict(os.environ, {"ACCOUNTS_DIR": startup, "WB_PROXY_USAGE_DIR": startup}):
        import wb_proxy as proxy

import wb_usage_io as ledger
import wb_data_backup as backup
import wb_ledger
from concurrent.futures import ThreadPoolExecutor
from wb_usage_board import UsageBoard


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "usage.jsonl")
        for obj, key, value in [
            (proxy, "USAGE_DIR", temp.name),
            (proxy, "USAGE_LOG", self.path),
            (proxy, "ACCOUNTS_DIR", temp.name),
            (proxy, "_usage_snap_state", {}),
            (proxy, "_analytics_state", {}),
            (proxy, "_series_state", {}),
        ]:
            mock = patch.object(obj, key, value)
            mock.start()
            self.addCleanup(mock.stop)
        env = patch.dict(os.environ, {"WB_USAGE_CACHE": "0", "WB_USAGE_DAY_BUCKETS": "1"})
        env.start()
        self.addCleanup(env.stop)

    def append(self, at, tokens=10):
        row = {"at": at, "total_tokens": tokens, "prompt_tokens": tokens,
               "model": "test-model", "account": "acct", "key": "test-key",
               "outcome": "completed", "credit": 1, "realm": "intl"}
        raw = json.dumps(row)
        self.assertGreater(ledger.append_line(self.path, raw), 0)
        return (raw + "\n").encode()

    def test_rotation_keeps_checkpoints_and_daily_limits(self):
        now = time.time()
        first = self.append(now - 1)
        key = ledger.log_key(self.path)
        tail = proxy._log_tail_signature(len(first))
        self.assertTrue(ledger.rotate(self.path, 1))
        ledger.maintain_archive(self.path, 1, threading.Event())
        self.assertEqual(ledger.log_key(self.path), key)
        self.assertEqual(proxy._log_tail_signature(len(first)), tail)
        second = self.append(now, 25)
        with ledger.open_log(self.path) as handle:
            self.assertEqual(handle.read(), first + second)
            handle.seek(len(first))
            self.assertEqual(handle.readline(), second)
        state = {"tokens": {}, "credits": {}, "models": {}, "keytokens": {}}
        totals, end = proxy._scan_daily_usage(0, state)
        self.assertEqual(totals["tokens"], {"acct": 35})
        self.assertEqual(totals["keytokens"], {"test-key": 35})
        self.assertEqual(end, len(first + second))

    def test_archive_index_uses_timestamp_extrema_not_append_order(self):
        with patch.object(ledger, "_INDEX_BLOCK_BYTES", 100):
            first = self.append(100)
            self.append(900)
            self.append(50, 30)
            self.assertTrue(ledger.rotate(self.path, 1))
            ledger.maintain_archive(self.path, 1, threading.Event())
            self.assertEqual(len(list(Path(self.path + ".segments").glob("*.gz"))), 1)
            with ledger.open_log(self.path) as src:
                src.seek(-8, os.SEEK_END)
                self.assertTrue(src.read().endswith(b"\n"))
                src.seek(0)
                self.assertEqual(src.readline(), first)
        blocks = list(ledger.iter_blocks(self.path, 50, 50))
        self.assertEqual(len(blocks), 1)
        self.assertGreater(blocks[0][0], 0)
        result = proxy._scan_usage_analytics_window(None, 50, 50)
        self.assertEqual(result["summary"]["total_tokens"], 30)
        self.assertEqual(proxy._log_complete_frontier(), ledger.log_key(self.path)[0])
        dest = self.path + ".export"
        ledger.export_log(self.path, dest)
        with self.assertRaises(FileExistsError):
            ledger.export_log(self.path, dest)
        with ledger.open_log(self.path) as src:
            self.assertEqual(Path(dest).read_bytes(), src.read())

    def test_unfinished_line_is_never_sealed(self):
        with open(self.path, "wb") as handle:
            handle.write(b'{"at": 1}')
        self.assertFalse(ledger.rotate(self.path, 1))
        self.assertFalse(ledger.has_archive(self.path))

    def test_writes_and_rotation_can_overlap_without_losing_rows(self):
        done = threading.Event()
        counts = []

        def produce(worker):
            for i in range(150):
                text = json.dumps({"at": i, "id": "%s:%s" % (worker, i)})
                counts.append(ledger.append_line(self.path, text))

        writers = [threading.Thread(target=produce, args=(i,)) for i in range(3)]
        for writer in writers:
            writer.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and any(w.is_alive() for w in writers):
            ledger.rotate(self.path, 900)
            ledger.maintain_archive(self.path, 900, done)
        for writer in writers:
            writer.join()
        self.assertEqual(len(counts), 450)
        self.assertTrue(all(counts))
        with ledger.open_log(self.path) as source:
            rows = [json.loads(line)["id"] for line in source]
        self.assertEqual(len(rows), 450)
        self.assertEqual(set(rows), {"%s:%s" % (w, i) for w in range(3) for i in range(150)})

    def test_batch_is_shared_and_historical_edges_are_inclusive(self):
        start = proxy._local_midnight(days_back=5)
        stamps = [proxy._local_midnight(start, -i) + 300 for i in range(6)]
        for i, stamp in enumerate(stamps, 1):
            self.append(stamp, i)
        parsed = []
        read = proxy._read_usage_rows

        def count(*args, **kwargs):
            if kwargs.get("capture") is not None:
                parsed.append(args[0])
            return read(*args, **kwargs)

        with patch.object(proxy, "_BOARD_SCAN_BYTES", 375), patch.object(
                proxy, "_read_usage_rows", side_effect=count):
            proxy._warm_usage_board(threading.Event(), lambda *_: None)
        self.assertGreater(len(parsed), 1)
        self.assertEqual(parsed, sorted(set(parsed)))
        lo, hi = stamps[1], stamps[4]
        exact = proxy._scan_usage_analytics_window(None, lo, hi)
        with patch.object(proxy._usage_scan_local, "board_window", True, create=True):
            merged = proxy._compute_usage_analytics_uncached(since=lo, until=hi)
        self.assertEqual(merged["summary"]["window"]["total_tokens"], 14)
        self.assertEqual(merged["summary"]["window"]["credit"],
                         exact["summary"]["credit"])
        series = proxy._board_series(lo, hi, 86400)
        self.assertEqual(sum(day["total_tokens"] for day in series["series"]), 14)

    def test_restart_restores_three_folds_after_compression(self):
        now = time.time()
        first = self.append(now - 2)
        persist = {"WB_USAGE_CACHE": "1", "WB_USAGE_CACHE_MIN_BYTES": "0"}
        with patch.dict(os.environ, persist), patch.object(proxy, "USAGE_BOARD", object()):
            proxy._warm_usage_board(threading.Event(), lambda *_: None)
            self.assertTrue(ledger.rotate(self.path, 1))
            ledger.maintain_archive(self.path, 1, threading.Event())
            second = self.append(now, 25)
            proxy._usage_snap_state.clear()
            proxy._analytics_state.clear()
            proxy._series_state.clear()
            proxy._usage_cache_forget()
            reader = proxy._read_usage_rows
            with patch.object(proxy, "_read_usage_rows", wraps=reader) as calls:
                proxy._warm_usage_board(threading.Event(), lambda *_: None)
            captures = [call.args[0] for call in calls.call_args_list
                        if call.kwargs.get("capture") is not None]
            self.assertEqual(captures, [len(first)])
            self.assertEqual(proxy._series_state[None]["offset"], len(first + second))
            totals = proxy._analytics_state[None]["maps"]["summary"]["total_tokens"]
            self.assertEqual(totals, 35)

    def test_cold_rebuild_reuses_seals_and_repairs_only_a_bad_summary(self):
        midnight = proxy._local_midnight()
        self.append(midnight - 86400, 9)
        self.append(midnight - 86400 + 3600, 12)
        self.assertTrue(ledger.rotate(self.path, 1))
        ledger.maintain_archive(self.path, 1, threading.Event())
        self.append(midnight + 60, 15)
        self.append(midnight - 86400 + 3600, 4)
        self.assertTrue(ledger.rotate(self.path, 1))
        ledger.maintain_archive(self.path, 1, threading.Event())
        tail = self.append(midnight + 61, 6)
        entries = ledger.sealed_segments(self.path)
        reset = lambda: (proxy._usage_snap_state.clear(), proxy._analytics_state.clear(),
                         proxy._series_state.clear(), proxy._usage_cache_forget())
        with patch.dict(os.environ, {"WB_USAGE_CACHE": "1"}), patch.object(
                proxy, "USAGE_BOARD", object()), patch.object(proxy, "_usage_cache_maybe_save"):
            stop = threading.Event()
            proxy._warm_usage_board(stop, lambda *_: None)
            for entry in entries:
                plain = entry[4]
                self.assertTrue(os.path.isfile(plain + ".rollup.gz"))
                self.assertTrue(proxy._archive_rollup_valid(ledger.read_rollup(plain),
                    proxy._archive_rollup_context(plain), proxy._pricing_inputs()))
            first = proxy._compute_usage_analytics_uncached()
            reset()
            with patch.object(proxy, "_read_usage_rows", wraps=proxy._read_usage_rows) as read:
                proxy._warm_usage_board(stop, lambda *_: None)
                parsed = [call.args[0] for call in read.call_args_list
                          if call.args[2] > call.args[0]]
            self.assertEqual(parsed, [ledger.log_key(self.path)[0] - len(tail)])
            self.assertEqual(proxy._compute_usage_analytics_uncached(), first)
            self.assertEqual(first["summary"]["all_time"]["total_tokens"], 46)
            self.assertEqual(proxy._series_state[None]["days"][proxy._local_day_key(
                midnight - 3600)]["total_tokens"], 25)

            plain = entries[1][4]
            summary_path = Path(plain + ".rollup.gz")
            incomplete = ledger.read_rollup(plain)
            del incomplete["states"][0]["hours_floor_at"]
            invalid_deflate = bytes.fromhex("1f8b08000000000000ff070000000000000000")
            for damage in ("header", "deflate", "missing field"):
                with self.subTest(damage=damage):
                    if damage == "missing field":
                        ledger.write_rollup(plain, incomplete)
                    else:
                        summary_path.write_bytes(b"corrupted" if damage == "header" else invalid_deflate)
                    reset()
                    with patch.object(proxy, "_read_usage_rows", wraps=proxy._read_usage_rows) as read:
                        proxy._warm_usage_board(stop, lambda *_: None)
                        parsed = [call.args[0] for call in read.call_args_list
                                  if call.args[2] > call.args[0]]
                    self.assertEqual(parsed, [entries[1][0], ledger.log_key(self.path)[0] - len(tail)])
                    self.assertEqual(proxy._compute_usage_analytics_uncached(), first)

    def test_today_preview_has_no_accumulated_value(self):
        now = time.time()
        today = proxy._local_midnight(now)
        self.append(today - 5, 100)
        self.assertTrue(ledger.rotate(self.path, 1))
        ledger.maintain_archive(self.path, 1, threading.Event())
        self.append(today, 15)
        payload = proxy._preview_usage_today(("today", None, None), threading.Event())
        self.assertEqual(payload["summary"]["window"]["total_tokens"], 15)
        self.assertNotIn("all_time", payload["summary"])
        self.assertIsNone(proxy._preview_usage_today(("all", None, None), threading.Event()))

    def test_recent_version_avoids_reloading_and_changes_on_append(self):
        self.append(time.time() - 1, 1)
        key = (10, "all", 1, None, None, None, None)
        with patch.object(proxy, "_recent_replies", proxy.OrderedDict()), patch.object(
                proxy, "recent_usage", wraps=proxy.recent_usage) as read:
            first = proxy._versioned_recent_reply(key, None)
            same = proxy._versioned_recent_reply(key, first["revision"])
            self.assertEqual(same, {"revision": first["revision"], "unchanged": True})
            self.assertEqual(read.call_count, 1)
            self.append(time.time(), 2)
            changed = proxy._versioned_recent_reply(key, first["revision"])
            self.assertNotEqual(changed["revision"], first["revision"])
            self.assertEqual(changed["rows"][0]["total_tokens"], 2)
            self.assertEqual(read.call_count, 2)


class DataBackupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source = {group: root / "source" / group for group in backup.GROUPS}
        self.target = {group: root / "target" / group for group in backup.GROUPS}
        for path in (*self.source.values(), *self.target.values()):
            path.mkdir(parents=True)

    def archive(self):
        stream = io.BytesIO()
        backup.write_zip(self.source, stream)
        return stream.getvalue()

    def stage(self, payload):
        return backup.stage(self.target, io.BytesIO(payload), len(payload))

    def test_board_rollups_boundaries_restart_late_events_and_prune(self):
        root = self.source["usage"]
        wb_ledger.convert(root)
        db = wb_ledger.Ledger(root, proxy.row_realm)
        start = 1728000000
        rows = []
        def append(at, realm, outcome="completed"):
            row = dict(at=at, realm=realm, model="test", account="demo", key="test",
                       outcome=outcome, total_tokens=5, credit=.25)
            rows.append(row)
            db.append((json.dumps(row) + "\n").encode())
        def snapshot():
            return proxy.wb_board_rollups.snapshot(proxy, db, threading.Event(), lambda *x: None)
        with patch.object(wb_ledger, "CURRENT", db), patch.object(proxy, "USAGE_DB", db), \
                patch.object(proxy, "USAGE_LOG", db.path), patch.object(proxy, "ACCOUNTS_DIR", str(self.source["accounts"])):
            for i in range(150):
                append(start+3600*i, "intl" if i%2 else "cn")
            append(start+55, "intl", "failed")
            append(start+100, "cn", "client_aborted")
            with snapshot() as view:
                self.assertEqual(view.lifetime("all")["summary"]["requests"], 150)
            with patch.object(proxy, "_fold_usage_analytics", side_effect=AssertionError("rescan")):
                with snapshot() as view:
                    self.assertEqual(view.lifetime("cn")["summary"]["requests"], 75)
            append(start+56, "intl")
            with snapshot() as view:
                for realm in ("intl", "all", "cn"):
                    for lo, hi in [(start+55,start+56), (start,start+3600), (start+4,start+280000),
                                   (None,start+100), (start+56,None), (start+3600,start+3600)]:
                        total, window = view.analytics(realm, lo, hi)
                        expected = proxy._new_analytics_maps()
                        for row in rows:
                            if (lo is None or row["at"] >= lo) and (hi is None or row["at"] <= hi):
                                proxy._fold_usage_analytics(row, realm, expected, proxy._ANALYTICS_WINDOW,
                                                            view.pricing[0], pricing=view.pricing)
                        self.assertEqual(proxy._merge_analytics_halves(total, window),
                                         proxy._merge_analytics_halves(total, expected))
                        if lo is not None and hi is not None:
                            for step in (60,3600,86400):
                                self.assertEqual(view.series(lo,hi,step,realm)["series"],
                                    proxy._usage_timeseries_scan(None if realm=="all" else realm,
                                                                 lo,hi,step)["series"])
            self.assertNotIn("usage/"+proxy.wb_board_rollups.NAME,
                             zipfile.ZipFile(io.BytesIO(self.archive())).namelist())
            proxy.prune_usage_history(keep_days=0, keep_rows=5)
            with snapshot() as view:
                self.assertEqual(view.lifetime("all")["summary"]["requests"],151)

    def test_restore_choice_and_native_snapshot(self):
        (self.source["accounts"] / "quota_scan.json").write_bytes(b'{"scans":[]}')
        source = self.source["usage"] / "usage.jsonl"
        source.write_bytes(b'{"credit":2,"total_tokens":5}\n')
        (self.source["usage"] / "limit-events.jsonl").write_bytes(b'{"at":2}\n')
        payload = self.archive()
        for convert in (False, True):
            status = self.stage(payload)
            self.assertEqual(status["storage"], "legacy")
            backup.choose(self.target, status["id"], True, convert)
            self.assertEqual(backup.apply_pending(self.target), "restored")
            root = self.target["usage"]
            self.assertEqual((root / "usage.jsonl").exists(), not convert)
            self.assertEqual((root / wb_ledger.NAME).exists(), convert)
        db = wb_ledger.Ledger(root, proxy.row_realm, self.target["accounts"])
        self.assertFalse((root / "limit-events.jsonl").exists())
        with patch.object(wb_ledger, "CURRENT", db):
            scans = self.target["accounts"] / "quota_scan.json"
            self.assertFalse(scans.exists())
            with wb_ledger.data_file(scans) as f:
                self.assertEqual(json.load(f), {"scans":[]})
            with wb_ledger.data_file(root / "limit-events.jsonl", "rb") as f:
                self.assertEqual(f.read(), b'{"at":2}\n')
            with db.open("rb", None) as snapshot:
                with ThreadPoolExecutor(5) as pool:
                    sizes = list(pool.map(lambda i: ledger.append_line(db.path, json.dumps(
                        dict(at=i+1, total_tokens=3, realm="intl", credit=1))), range(50)))
                self.assertTrue(all(sizes))
                self.assertEqual(snapshot.read(), source.read_bytes())
                self.assertFalse(Path(db.path).exists())
                result = io.BytesIO()
                backup.write_zip(self.target, result)
        self.assertEqual(db.status()["rows"], 51)
        with zipfile.ZipFile(result) as archive:
            self.assertIn("usage/ledger.sqlite3", archive.namelist())
            self.assertNotIn("usage/usage.jsonl", archive.namelist())
        status = self.stage(result.getvalue())
        self.assertEqual(status["storage"], "sqlite")
        with self.assertRaises(backup.BackupError):
            backup.choose(self.target, status["id"], True, True)
        backup.choose(self.target, status["id"], True)
        self.assertEqual(backup.apply_pending(self.target), "restored")
        self.assertEqual(wb_ledger.validate(db.file)["tokens"], 155)
        with patch.object(wb_ledger, "CURRENT", db), patch.object(proxy, "USAGE_LOG", db.path):
            for keep in (20, 5):
                proxy.prune_usage_history(keep_days=0, keep_rows=keep)
                self.assertEqual(db.status()["rows"], keep)
                self.assertEqual(wb_ledger.validate(db.file)["tokens"], 155)

    def test_failed_conversion_does_not_replace_live_data(self):
        marker = self.target["usage"] / "usage.jsonl"
        marker.write_bytes(b'{"at":1}\n')
        (self.source["usage"] / "usage.jsonl").write_bytes(b'{"at":2}\n')
        status = self.stage(self.archive())
        backup.choose(self.target, status["id"], True, True)
        with patch.object(wb_ledger, "convert", side_effect=ValueError("boom")):
            self.assertEqual(backup.apply_pending(self.target), "failed")
        self.assertEqual(marker.read_bytes(), b'{"at":1}\n')
        self.assertFalse((marker.parent / wb_ledger.NAME).exists())

    def test_invalid_native_snapshot_does_not_replace_live_data(self):
        wb_ledger.convert(self.source["usage"])
        cx = sqlite3.connect(self.source["usage"] / wb_ledger.NAME)
        try:
            cx.execute("UPDATE metadata SET state='{}'")
            cx.commit()
        finally:
            cx.close()
        marker = self.target["accounts"] / "settings.json"
        marker.write_bytes(b'{}')
        status = self.stage(self.archive())
        backup.choose(self.target, status["id"], True)
        self.assertEqual(backup.apply_pending(self.target), "failed")
        self.assertTrue(marker.exists())

    def test_round_trip_includes_sealed_ledger_settings_bridge_and_wal(self):
        accounts = self.source["accounts"]
        usage = self.source["usage"]
        (accounts / "settings.json").write_text('{"version":"fixture"}', encoding="utf-8")
        (self.source["subbridge-data"] / "config.yaml").write_text("fixture", encoding="utf-8")
        log = str(usage / "usage.jsonl")
        ledger.append_line(log, '{"credit": 2}')
        self.assertTrue(ledger.rotate(log, 1))
        ledger.append_line(log, '{"credit": 3}')
        ledger.maintain_archive(log, 1, threading.Event())
        db = sqlite3.connect(usage / "logs.sqlite3")
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE demo (credit INTEGER)")
            db.execute("INSERT INTO demo VALUES (8)")
            db.commit()
            payload = self.archive()
        finally:
            db.close()
        (self.target["accounts"] / "old.json").write_text("old", encoding="utf-8")

        state = self.stage(payload)
        backup_id = state["id"]
        self.assertEqual(state["phase"], "ready")
        self.assertIsNone(backup.apply_pending(self.target))
        self.assertTrue((self.target["accounts"] / "old.json").exists())
        backup.choose(self.target, backup_id, True)
        self.assertEqual(backup.apply_pending(self.target), "restored")
        self.assertEqual(backup.status(self.target)["phase"], "restored")
        self.assertEqual((self.target["usage"] / "usage.jsonl").read_bytes(),
                         b'{"credit": 2}\n{"credit": 3}\n')
        self.assertEqual((self.target["accounts"] / "settings.json").read_text(),
                         '{"version":"fixture"}')
        self.assertEqual((self.target["subbridge-data"] / "config.yaml").read_text(), "fixture")
        self.assertFalse((self.target["accounts"] / "old.json").exists())
        saved = self.target["accounts"] / backup.CONTROL / backup_id / "previous" / "old.json"
        self.assertEqual(saved.read_text(), "old")
        restored = sqlite3.connect(self.target["usage"] / "logs.sqlite3")
        try:
            self.assertEqual(restored.execute("SELECT credit FROM demo").fetchone(), (8,))
        finally:
            restored.close()

    def test_unsafe_paths_and_file_kinds_are_rejected_before_staging(self):
        link = zipfile.ZipInfo("accounts/link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        for names in (
            ("accounts/../escaped",), ("accounts/C:/escaped",),
            ("accounts/aux.txt",), ("accounts/Name/a", "accounts/name/b"),
            ("accounts/.wb-data-backup/state.json",), (link,),
        ):
            with self.subTest(names=names):
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w") as archive:
                    archive.writestr("manifest.json", json.dumps(
                        {"format": backup.FORMAT, "groups": ["accounts", "usage"]}))
                    for name in names:
                        archive.writestr(name, "fixture")
                with self.assertRaises(backup.BackupError):
                    self.stage(stream.getvalue())
                self.assertEqual(backup.status(self.target)["phase"], "idle")

    def test_failed_install_restores_all_original_data_and_can_cancel(self):
        old_accounts = self.target["accounts"] / "old.json"
        old_accounts.write_text("old", encoding="utf-8")
        old_usage = self.target["usage"] / "usage.jsonl"
        old_usage.write_text("old ledger", encoding="utf-8")
        (self.source["accounts"] / "new.json").write_text("new", encoding="utf-8")
        (self.source["usage"] / "usage.jsonl").write_text('{"credit": 4}\n', encoding="utf-8")
        first = self.stage(self.archive())
        backup.choose(self.target, first["id"], False)
        self.assertEqual(backup.status(self.target)["phase"], "cancelled")
        state = self.stage(self.archive())
        backup.choose(self.target, state["id"], True)
        replace = os.replace

        def fail_install(source, destination):
            if Path(destination) == old_usage and Path(source).parent.name == "staged":
                raise OSError("injected restore failure")
            return replace(source, destination)

        with patch.object(backup.os, "replace", side_effect=fail_install):
            self.assertEqual(backup.apply_pending(self.target), "failed")
        self.assertEqual(old_accounts.read_text(), "old")
        self.assertEqual(old_usage.read_text(), "old ledger")
        self.assertFalse((self.target["accounts"] / "new.json").exists())

    def test_next_start_rolls_back_an_interrupted_restore(self):
        source = self.source["accounts"] / "settings.json"
        target = self.target["accounts"] / "settings.json"
        source.write_text("backup", encoding="utf-8")
        target.write_text("live", encoding="utf-8")
        state = self.stage(self.archive())
        backup.choose(self.target, state["id"], True)
        replace = os.replace

        def interrupt_install(source, destination):
            if Path(destination) == target and Path(source).parent.name == "staged":
                raise KeyboardInterrupt
            return replace(source, destination)

        with patch.object(backup.os, "replace", side_effect=interrupt_install):
            with self.assertRaises(KeyboardInterrupt):
                backup.apply_pending(self.target)
        self.assertEqual(backup.status(self.target)["phase"], "applying")
        self.assertEqual(backup.apply_pending(self.target), "failed")
        self.assertEqual(target.read_text(), "live")


class BoardTests(unittest.TestCase):
    def test_preview_is_published_before_the_history_job_completes(self):
        entered = threading.Event()
        release = threading.Event()

        def build(*args):
            entered.set()
            release.wait(3)
            return {"complete": True}, {}

        board = UsageBoard(lambda: 123, lambda stop: None, build, self.fail,
                           preview=lambda key, stop: {"today": 10})
        board.start()
        self.addCleanup(board.close)
        self.addCleanup(release.set)
        board.request("today", "", "")
        self.assertTrue(entered.wait(1))
        interim = board.request("today", "", "")
        self.assertEqual(interim["preview"], {"today": 10})
        self.assertTrue(interim["pending"])
        self.assertNotIn("core", interim)
        polled = board.request("today", "", "", preview_revision=interim["preview_revision"])
        self.assertNotIn("preview", polled)

    def test_background_build_and_revision_only_poll(self):
        release = threading.Event()
        builds = []
        errors = []

        def build(key, matrix, stop, progress):
            builds.append(key)
            release.wait(timeout=2)
            progress(20, 20)
            return {"analytics": 7}, {"perf": 12}

        board = UsageBoard(lambda: 20, lambda stop: None, build, errors.append)
        board.start()
        self.addCleanup(board.close)
        first = board.request("test", "", "", closed=True)
        self.assertTrue(first["pending"])
        self.assertNotIn("core", first)
        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = board.request("test", "", "", closed=True)
            if not result["pending"]:
                break
            time.sleep(.01)
        self.assertEqual(result["core"], {"analytics": 7})
        self.assertEqual(result["indexed_bytes"], 20)
        same = board.request("test", result["revision"], result["matrix_revision"], closed=True)
        self.assertNotIn("core", same)
        self.assertNotIn("matrix", same)
        self.assertEqual(builds, ["test"])
        self.assertEqual(errors, [])


class LegacyConvertCorruptionTests(unittest.TestCase):
    def test_convert_and_measure_skip_corrupt_lines_and_strip_leading_nuls(self):
        with tempfile.TemporaryDirectory() as tmp:
            usage = Path(tmp) / "usage"
            usage.mkdir()
            valid1 = json.dumps({"at": 100.0, "total_tokens": 10, "prompt_tokens": 10,
                                 "model": "m1", "account": "a1", "key": "k1",
                                 "outcome": "completed", "credit": 1.5, "realm": "intl"}).encode()
            valid2 = json.dumps({"at": 200.0, "total_tokens": 20, "prompt_tokens": 20,
                                 "model": "m1", "account": "a1", "key": "k1",
                                 "outcome": "completed", "credit": 2.5, "realm": "intl"}).encode()
            (usage / "usage.jsonl").write_bytes(
                valid1 + b"\n"
                + b".7}\r\n"
                + b"\n"
                + b"\xff\xfe\xfd\n"
                + b"[1, 2, 3]\n"
                + (b"\x00" * 16) + valid2 + b"\r\n"
            )
            expected = wb_ledger.measure_upgrade(usage)
            self.assertEqual(expected["total"], 2)
            self.assertEqual(expected["requests"], 2)
            self.assertEqual(expected["tokens"], 30)
            self.assertAlmostEqual(expected["credit"], 4.0)

            state = wb_ledger.convert(usage, expected=expected)
            self.assertEqual(state["rows"], 2)
            self.assertEqual(state["conversion"]["skipped"], 3)
            wb_ledger.validate(usage / wb_ledger.NAME)


if __name__ == "__main__":
    unittest.main()

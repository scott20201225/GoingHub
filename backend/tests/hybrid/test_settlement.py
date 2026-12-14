"""Settlement invariants on disposable primary ledgers, without a gateway or network."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

BACKEND = Path(__file__).resolve().parents[2] / "backend"
sys.path.insert(0, str(BACKEND))
import wb_data_backup as backup
import wb_ledger
from wb_gateway_control import GatewayControl

if __package__:
    from . import test_native_leases
else:
    import test_native_leases

ROW = dict(at=1700000000, realm="cn", model="mock", account="mock-account", key="mock-id",
           outcome="completed", prompt_tokens=5, completion_tokens=2, reasoning_tokens=1,
           cached_tokens=3, total_tokens=7, credit=0.0123456789)


class SettlementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wb-settlement-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.directories("source")
        wb_ledger.convert(self.source["usage"])
        self.db = wb_ledger.Ledger(self.source["usage"], lambda row: "cn")
        self.addCleanup(self.db.close)

    def directories(self, name):
        paths = {group: self.root / name / group for group in backup.GROUPS}
        for path in paths.values():
            path.mkdir(parents=True)
        return paths

    def verify(self, db, n):
        with db.connect() as cx:
            state = wb_ledger._verify(cx)
            self.assertEqual((state["requests"], state["tokens"]), (n, n * 7))
            self.assertAlmostEqual(state["credit"], n * ROW["credit"], places=12)
            self.assertEqual(cx.execute("SELECT n,prompt_tokens,completion_tokens,reasoning_tokens,"
                                        "cached_tokens,total_tokens FROM account_totals").fetchall(),
                             [(n, 5*n, 2*n, n, 3*n, 7*n)] if n else [])

    def test_replay_conflict_and_identity(self):
        db = self.db
        self.assertIsNone(db.hybrid_check("req", "a"))
        self.assertEqual(db.hybrid_commit("req", "e", "a", ROW), "conflict")
        self.assertTrue(db.hybrid_begin("req", "e"))
        self.assertFalse(db.hybrid_begin("req", "e"))
        db.hybrid_unresolved("req", "wrong")
        self.assertEqual(db.hybrid_commit("req", "wrong", "a", ROW), "conflict")
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        row = dict(ROW, request_id="spoof", gateway_event_id="spoof:2", note="fixture-only")
        self.assertEqual(db.hybrid_commit("req", "e", "a", row), "committed")
        self.assertEqual(row["request_id"], "spoof")
        db.hybrid_unresolved("req", "e")
        self.assertFalse(db.hybrid_begin("req", "next"))
        for digest, result in [("a", "already_committed"), ("b", "conflict")]:
            self.assertEqual(db.hybrid_check("req", digest), result)
            self.assertEqual(db.hybrid_commit("req", "e", digest, ROW), result)
        with db.open("rb", None) as stream:
            raw = stream.read()
            self.assertEqual(json.loads(raw), dict(row, request_id="req", gateway_event_id="req:0"))
            self.assertEqual(len(raw), db.key()[0])
            self.assertTrue(raw.endswith(b"\n"))
        with db.connect() as cx:
            data, = cx.execute("SELECT data FROM extra WHERE name='hybrid_settled'").fetchone()
            self.assertEqual(set(json.loads(data)), {"request_id", "epoch", "ts_ms", "digest"})
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.verify(db, 1)

    def test_reuse_is_exclusive_and_preserves_transaction_settings(self):
        db = self.db
        db.hybrid_recover("e")
        self.assertIsNone(db._hybrid_writer)
        with patch.object(db, "connection", wraps=db.connection) as opened:
            db.hybrid_begin("one", "e")
            writer = db._hybrid_writer
            statements = []
            writer.set_trace_callback(statements.append)
            with ThreadPoolExecutor(1) as pool:
                result = pool.submit(db.hybrid_commit, "one", "e", "d", ROW)
                self.assertEqual(result.result(timeout=10), "committed")
                pool.submit(db.hybrid_begin, "two", "e").result(timeout=10)
                pool.submit(db.hybrid_unresolved, "two", "e").result(timeout=10)
            writer.set_trace_callback(None)
            self.assertEqual(statements.count("BEGIN IMMEDIATE"), 3)
            self.assertEqual(statements.count("COMMIT"), 3)
            opened.assert_called_once_with(check_same_thread=False)
            self.assertFalse(writer.in_transaction)
            with db.connect() as reader:
                for pragma in ("synchronous", "journal_mode", "trusted_schema", "busy_timeout"):
                    sql = "PRAGMA " + pragma
                    self.assertEqual(writer.execute(sql).fetchone(), reader.execute(sql).fetchone())
            db.hybrid_check("one", "d")
            db.hybrid_counts()
            db.append((json.dumps(ROW) + "\n").encode())
            self.assertEqual(opened.call_count, 5)
        self.verify(db, 2)

    def test_close_waits_for_commit_and_fences_late_calls(self):
        db = self.db
        db.hybrid_begin("r", "old")
        writer = db._hybrid_writer
        started, release, closing = threading.Event(), threading.Event(), threading.Event()
        save = wb_ledger._save

        def pause(cx, state):
            save(cx, state)
            started.set()
            self.assertTrue(release.wait(10))

        def shutdown():
            closing.set()
            db.hybrid_close()

        with patch.object(wb_ledger, "_save", pause), ThreadPoolExecutor(2) as pool:
            commit = pool.submit(db.hybrid_commit, "r", "old", "d", ROW)
            try:
                self.assertTrue(started.wait(5))
                stop = pool.submit(shutdown)
                self.assertTrue(closing.wait(5))
                self.assertFalse(stop.done())
                self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
            finally:
                release.set()
            self.assertEqual(commit.result(timeout=5), "committed")
            stop.result(timeout=5)
        db.hybrid_close()
        with self.assertRaises(sqlite3.ProgrammingError):
            writer.execute("SELECT 1")
        with self.assertRaises(sqlite3.OperationalError):
            db.hybrid_begin("late", "old")
        db.hybrid_recover("new")
        self.assertTrue(db.hybrid_begin("next", "new"))
        self.verify(db, 1)

    def test_replacement_requires_recovery_and_mid_transaction_swap_rolls_back(self):
        db = self.db
        db.hybrid_recover("old")
        db.hybrid_begin("r", "old")
        # Windows forbids replacing a file with live SQLite handles. Simulate
        # the identity change at the pre-commit check, then swap real files.
        with patch.object(db, "_file_identity", side_effect=[db._hybrid_identity, (0, -1)]):
            with self.assertRaisesRegex(sqlite3.OperationalError, "replaced"):
                db.hybrid_commit("r", "old", "d", ROW)
        self.assertIsNone(db._hybrid_writer)
        self.verify(db, 0)
        other = self.directories("swap")["usage"]
        wb_ledger.convert(other)
        replacement = wb_ledger.Ledger(other, None)
        replacement.hybrid_begin("pending", "old")
        replacement.close()
        os.replace(other / wb_ledger.NAME, db.file)
        with self.assertRaisesRegex(sqlite3.OperationalError, "replaced"):
            db.hybrid_begin("late", "old")
        db.hybrid_recover("new")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))
        self.assertEqual(db.hybrid_commit("pending", "old", "d", ROW), "conflict")
        self.assertTrue(db.hybrid_begin("new", "new"))
        self.assertEqual(db.hybrid_commit("new", "new", "d", ROW), "committed")
        self.verify(db, 1)

    def test_concurrent_writers(self):
        db = self.db
        db.keep_open()
        barrier = threading.Barrier(12, timeout=15)

        def submit(i):
            barrier.wait()
            created = db.hybrid_begin("shared", "e")
            barrier.wait()
            digest = str(i % 2)
            result = db.hybrid_commit("shared", "e", digest, ROW)
            rid = "unique-" + str(i)
            self.assertTrue(db.hybrid_begin(rid, "e"))
            self.assertEqual(db.hybrid_commit(rid, "e", digest, ROW), "committed")
            return created, digest, result

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(submit, range(12)))
        self.assertEqual(sum(created for created, _, _ in results), 1)
        winner, = [d for _, d, result in results if result == "committed"]
        for _, digest, result in results:
            if result != "committed":
                self.assertEqual(result, "already_committed" if digest == winner else "conflict")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.verify(db, 13)

    def test_rollback_after_append_and_locked_writer(self):
        db = self.db
        db.hybrid_begin("r", "e")
        with db.connect(True) as cx:
            cx.execute("""CREATE TRIGGER fail_marker BEFORE UPDATE ON extra
                          WHEN NEW.name='hybrid_settled' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fault"):
            db.hybrid_commit("r", "e", "d", ROW)
        self.verify(db, 0)
        with db.connect(True) as cx:
            cx.execute("DROP TRIGGER fail_marker")
            self.assertIsNone(db._hybrid_writer)
            connect = db.connection

            def impatient(**kwargs):
                other = connect(**kwargs)
                other.execute("PRAGMA busy_timeout=10")
                return other

            with patch.object(db, "connection", impatient), self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                db.hybrid_commit("r", "e", "d", ROW)
        self.assertIsNone(db.hybrid_check("r", "d"))
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        self.assertEqual(db.hybrid_commit("r", "e", "d", ROW), "committed")
        self.verify(db, 1)

    def test_full_database_rolls_back(self):
        db = self.db
        self.assertTrue(db.hybrid_begin("full", "e"))
        cx = db._hybrid_writer
        pages = cx.execute("PRAGMA page_count").fetchone()[0]
        cx.execute(f"PRAGMA max_page_count={pages}")
        with self.assertRaisesRegex(sqlite3.OperationalError, "full"):
            db.hybrid_commit("full", "e", "d", dict(ROW, note="x" * 262144))
        self.verify(db, 0)
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        db.hybrid_unresolved("full", "e")
        self.assertEqual(db.hybrid_commit("full", "e", "d", ROW), "conflict")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))

    @unittest.skipUnless(os.name == "nt", "Windows file read-only attribute")
    def test_t022_readonly_file_after_intent(self):
        db = self.db
        db.hybrid_recover("old")
        self.assertTrue(db.hybrid_begin("r", "old"))
        # Close the existing writable handle before changing the file attribute.
        # Recovering the same epoch leaves its durable intent pending.
        db.hybrid_recover("old")
        path = Path(db.file)
        mode = path.stat().st_mode
        try:
            path.chmod(stat.S_IREAD)
            self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
            with self.assertRaises(sqlite3.OperationalError) as fault:
                db.hybrid_commit("r", "old", "d", ROW)
            self.assertEqual(fault.exception.sqlite_errorcode & 255, sqlite3.SQLITE_READONLY)
            self.assertIsNone(db._hybrid_writer)
            with self.assertLogs("wb_ledger", "ERROR"), self.assertRaises(sqlite3.OperationalError):
                db.hybrid_begin("later", "old")
            with self.assertRaises(sqlite3.OperationalError):
                db.hybrid_unresolved("r", "old")
        finally:
            path.chmod(mode)
        self.assertIsNone(db.hybrid_check("r", "d"))
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        db.hybrid_recover("new")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))
        self.assertEqual(db.hybrid_commit("r", "old", "d", ROW), "conflict")
        self.verify(db, 0)

    def test_t022_ignored_writes(self):
        # SQLite RAISE(IGNORE) skips one statement without raising an exception.
        # A missing intent/event/rollup/marker must still abort the transaction.
        db = self.db
        for table, action in (("extra", "INSERT"), ("events", "INSERT"),
                              ("account_totals", "INSERT"), ("metadata", "INSERT"),
                              ("extra", "UPDATE")):
            rid = action + table
            begin = rid == "INSERTextra"
            if not begin:
                self.assertTrue(db.hybrid_begin(rid, "e"))
            with db.connect(True) as cx:
                cx.execute(f"CREATE TRIGGER skip BEFORE {action} ON {table} "
                           "BEGIN SELECT RAISE(IGNORE); END")
            try:
                with self.subTest(statement=rid), self.assertRaises(sqlite3.IntegrityError):
                    if begin:
                        db.hybrid_begin(rid, "e")
                    else:
                        db.hybrid_commit(rid, "e", "d", ROW)
            finally:
                with db.connect(True) as cx:
                    cx.execute("DROP TRIGGER skip")
            self.assertIsNone(db.hybrid_check(rid, "d"))
            self.verify(db, 0)
            if not begin:
                db.hybrid_unresolved(rid, "e")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=4))

    def test_t022_incomplete_recovery_stays_fenced(self):
        db = self.db
        db.hybrid_recover("old")
        self.assertTrue(db.hybrid_begin("r", "old"))
        with db.connect(True) as cx:
            cx.execute("""CREATE TRIGGER skip BEFORE UPDATE ON extra
                          WHEN NEW.name='hybrid_unresolved' BEGIN SELECT RAISE(IGNORE); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            db.hybrid_unresolved("r", "old")
        with self.assertRaises(sqlite3.IntegrityError):
            db.hybrid_recover("new")
        with self.assertLogs("wb_ledger", "ERROR"), self.assertRaises(sqlite3.OperationalError):
            db.hybrid_begin("late", "new")
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        with db.connect(True) as cx:
            epoch, = cx.execute("SELECT data FROM extra WHERE name='hybrid_epoch'").fetchone()
            self.assertEqual(json.loads(epoch), "old")
            cx.execute("DROP TRIGGER skip")
        db.hybrid_recover("new")
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))
        self.verify(db, 0)

    def test_m7_shutdown_quarantines_only_unsettled_intents(self):
        db = self.db
        owner = db.hybrid_recover("e", restart=True)
        for rid in ("done", "lost", "orphan"):
            self.assertTrue(db.hybrid_begin(rid, "e"))
        self.assertEqual(db.hybrid_commit("done", "e", "digest", ROW), "committed")
        self.assertEqual(db.hybrid_close(owner), 2)
        self.assertEqual(db.hybrid_close(owner), 0)
        self.assertIsNone(db._hybrid_writer)
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=2))
        self.assertEqual(db.hybrid_check("done", "digest"), "already_committed")
        db.hybrid_recover("next", restart=True)
        self.assertEqual(db.hybrid_commit("lost", "e", "d", ROW), "conflict")
        self.verify(db, 1)

    def test_m7_failed_shutdown_recovers_same_epoch_orphan(self):
        db = self.db
        owner = db.hybrid_recover("e", restart=True)
        self.assertTrue(db.hybrid_begin("lost", "e"))
        with db.connect(True) as cx:
            cx.execute("""CREATE TRIGGER fail BEFORE UPDATE ON extra
                          WHEN NEW.name='hybrid_unresolved' BEGIN SELECT RAISE(ABORT,'fault'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            db.hybrid_close(owner)
        self.assertIsNone(db._hybrid_writer)
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        with db.connect(True) as cx:
            cx.execute("DROP TRIGGER fail")
        replacement = db.hybrid_recover("e", restart=True)
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=1))
        self.assertEqual(db.hybrid_close(owner), 0)
        self.assertEqual(db.hybrid_commit("lost", "e", "d", ROW), "conflict")
        db.hybrid_close(replacement)
        self.verify(db, 0)

    def test_t023_terminal_outcomes(self):
        db = self.db
        self.assertTrue(db.hybrid_begin("unknown", "e"))
        for fields in (dict(outcome="unresolved"), dict(outcome=None), dict(outcome="unknown"),
                       dict(error=True), dict(status=503)):
            with self.subTest(fields=fields):
                self.assertEqual(db.hybrid_commit("unknown", "e", "d", dict(ROW, **fields)),
                                 "conflict")
        self.assertIsNone(db.hybrid_check("unknown", "d"))
        db.hybrid_unresolved("unknown", "e")
        self.assertEqual(db.hybrid_commit("unknown", "e", "d", ROW), "conflict")
        self.verify(db, 0)
        for outcome in ("failed", "client_aborted", "upstream_aborted"):
            self.assertTrue(db.hybrid_begin(outcome, "e"))
            row = dict(ROW, outcome=outcome)
            self.assertEqual(db.hybrid_commit(outcome, "e", "d", row), "committed")
            self.assertNotIn("error", row)
        with db.connect() as cx:
            self.assertEqual(cx.execute("SELECT count(*) FROM account_totals").fetchone(), (0,))
            state = wb_ledger._verify(cx)
            self.assertEqual((state["requests"], state["tokens"]), (3, 21))
            self.assertAlmostEqual(state["credit"], 3 * ROW["credit"], places=12)
            for outcome, raw in cx.execute("SELECT outcome,raw FROM events"):
                row = json.loads(raw)
                self.assertTrue(row["error"])
                self.assertEqual((row["request_id"], row["outcome"]), (outcome, outcome))

    def test_collision_never_overwrites_another_request(self):
        db = self.db
        with patch.object(wb_ledger.hashlib, "sha256") as hashed:
            hashed.return_value.digest.return_value = bytes(32)
            self.assertTrue(db.hybrid_begin("first", "e"))
            with self.assertRaises(sqlite3.IntegrityError):
                db.hybrid_begin("other", "e")
            self.assertEqual(db.hybrid_commit("first", "e", "d", ROW), "committed")
            with self.assertRaises(sqlite3.IntegrityError):
                db.hybrid_check("other", "d")
        self.verify(db, 1)

    def test_process_loss_before_commit_and_after_commit_before_ack(self):
        program = """
import os, sys, json, wb_ledger
db = wb_ledger.Ledger(sys.argv[1], None)
db.keep_open()
assert db.hybrid_begin('ack', 'old')
assert db.hybrid_commit('ack', 'old', 'd', json.loads(sys.argv[2])) == 'committed'
assert db.hybrid_begin('lost', 'old')
save = wb_ledger._save
def crash(cx, state):
    save(cx, state)
    os._exit(42)
wb_ledger._save = crash
db.hybrid_commit('lost', 'old', 'd', json.loads(sys.argv[2]))
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, self.db.directory, json.dumps(ROW)],
                                cwd=BACKEND, timeout=20)
        self.assertEqual(result.returncode, 42)
        db = wb_ledger.Ledger(self.db.directory, None)
        self.addCleanup(db.close)
        self.assertTrue(db.hybrid_begin("current", "new"))
        for _ in range(2):
            db.hybrid_recover("new")
            self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=1))
        self.assertFalse(db.hybrid_begin("late", "old"))
        self.assertFalse(db.hybrid_begin("lost", "new"))
        self.assertEqual(db.hybrid_commit("lost", "old", "d", ROW), "conflict")
        self.assertEqual(db.hybrid_commit("ack", "old", "d", ROW), "already_committed")
        self.verify(db, 1)

    def test_prune_and_wal_backup_restore(self):
        db = self.db
        db.keep_open()
        db.hybrid_recover("e")
        for rid in ("first", "second", "unknown", "pending"):
            self.assertTrue(db.hybrid_begin(rid, "e"))
        for rid in ("first", "second"):
            self.assertEqual(db.hybrid_commit(rid, "e", "d", ROW), "committed")
        for _ in range(2):
            db.hybrid_unresolved("unknown", "e")
        db.append((json.dumps(ROW) + "\n").encode())
        with patch.dict(os.environ, ACCOUNTS_DIR=str(self.source["accounts"]),
                        WB_PROXY_USAGE_DIR=db.directory, WB_PROXY_CATALOG_DIR=str(self.root / "catalog")):
            import wb_proxy
            with patch.object(wb_proxy, "_row_cost", return_value={"known": False}):
                result = db.prune(0, 1, None, wb_proxy._PrunedUsageAggregator())
        self.assertEqual(result["pruned_rows"], 2)
        self.assertEqual([r["_agg_count"] for r in db.archived()], [2])
        self.assertEqual(db.hybrid_commit("first", "e", "d", ROW), "already_committed")
        archive = io.BytesIO()
        backup.write_zip(self.source, archive)
        target = self.directories("restored")
        archive.seek(0)
        staged = backup.stage(target, archive, len(archive.getvalue()))
        backup.choose(target, staged["id"], True)
        self.assertEqual(backup.apply_pending(target), "restored")
        wb_ledger.validate(target["usage"] / wb_ledger.NAME)
        restored = wb_ledger.Ledger(target["usage"], None)
        self.addCleanup(restored.close)
        self.assertEqual(restored.hybrid_counts(), dict(pending=1, unresolved=1))
        restored.hybrid_recover("next")
        self.assertEqual(restored.hybrid_counts(), dict(pending=0, unresolved=2))
        self.assertEqual(restored.hybrid_commit("pending", "e", "d", ROW), "conflict")
        self.assertEqual(restored.hybrid_commit("first", "next", "d", ROW), "already_committed")
        self.assertEqual(restored.hybrid_check("second", "different"), "conflict")
        self.verify(restored, 3)


class SettlementFaults(unittest.TestCase):
    """Exercise real lease/control code with the synthetic admission fixture."""

    def fixture(self):
        case = test_native_leases.NativeLeases()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_t022_readonly_admission(self):
        case = self.fixture()
        db = case.db

        def readonly(**kwargs):
            return sqlite3.connect(Path(db.file).as_uri() + "?mode=ro", uri=True, **kwargs)

        # mode=ro works even as administrator and on filesystems ignoring chmod.
        with patch.object(db, "connection", readonly), self.assertLogs("wb_ledger", "ERROR") as logs:
            with self.assertRaises(sqlite3.OperationalError) as fault:
                db.hybrid_begin("probe", "first")
            self.assertEqual(fault.exception.sqlite_errorcode & 255, sqlite3.SQLITE_READONLY)
            code, reply = case.control.rpc("prepare", case.request)
            self.assertEqual((code, reply["decision"], reply["status"]), (200, "reject", 503))
            self.assertNotIn("upstream", reply)
            self.assertFalse(case.control.live)
            case.proxy.account_slot_release.assert_called_once_with(case.account)
            self.assertIsNone(db._hybrid_writer)
        self.assertEqual([r.getMessage() for r in logs.records],
                         ["Hybrid ledger admission failed (SQLITE_READONLY)"])
        self.assertEqual(db.hybrid_counts(), dict(pending=0, unresolved=0))
        self.assertEqual(case.rows(), [])

    def test_t022_readonly_after_prepare(self):
        case = self.fixture()
        case.prepare()
        db = case.db
        # Transition the actual cached writer to read-only after durable intent.
        db._hybrid_writer.execute("PRAGMA query_only=ON")
        control = GatewayControl(case.proxy, "first", ["chat"], ipc_token="fixture")
        control.native = case.control
        handler = Mock(headers={"X-WB-Internal-Token": "fixture", "X-WB-Internal-Epoch": "first"})
        handler._payload_or_error.return_value = case.finish
        control.handle("POST", "/_internal/gateway/finish", handler)
        handler._json.assert_not_called()
        self.assertEqual(handler._error.call_args.args[0], 503)
        case.proxy.log.assert_called_once_with("hybrid finish failed (OperationalError)", level="ERROR")
        self.assertIsNone(db._hybrid_writer)
        self.assertTrue(case.control.blocked)
        _, rejected = case.control.rpc("prepare", dict(case.request, request_id="later"))
        self.assertEqual((rejected["decision"], rejected["status"]), ("reject", 503))
        case.proxy.admitted.assert_called_once()
        self.assertEqual(db.hybrid_counts(), dict(pending=1, unresolved=0))
        self.assertIsNone(db.hybrid_check("req", "digest"))
        self.assertEqual(case.rows(), [])
        case.account.note_success.assert_not_called()
        case.control.close()
        replacement = case.start_control("next")
        self.assertTrue(replacement.blocked)
        case.assert_unknown()
        self.assertEqual(replacement.rpc("finish", case.finish)[0], 409)

    def test_t023_abort_and_failure_replays(self):
        for outcome, status, known in (("client_aborted", 499, False), ("client_aborted", 499, True),
                                       ("upstream_aborted", 502, True), ("failed", 429, False)):
            with self.subTest(outcome=outcome, known=known):
                case = self.fixture()
                case.prepare()
                msg = dict(case.finish, outcome=outcome, status=status,
                           usage=case.finish["usage"] if known else None)
                for expected in ("committed", "already_committed"):
                    code, reply = case.control.rpc("finish", msg)
                    self.assertEqual((code, reply["status"]), (200, expected))
                self.assertEqual(case.control.rpc("finish", case.finish)[0], 409)
                self.assertEqual(case.control.rpc("cancel", case.identity)[0], 200)
                case.assert_released()
                case.account.note_success.assert_not_called()
                case.proxy.reset_switch_counter.assert_not_called()
                case.proxy._after_usage_commit.assert_called_once()
                row, = case.rows()
                self.assertEqual((row["outcome"], row["status"], row["error"], row["gateway_event_id"]),
                                 (outcome, status, True, "req:0"))
                if known:
                    case.account.consume_credit.assert_called_once_with(0.125)
                else:
                    case.account.consume_credit.assert_not_called()
                    self.assertTrue(row["usage_missing"])
                with case.db.connect() as cx:
                    state = wb_ledger._verify(cx)
                    self.assertEqual((state["requests"], state["tokens"], state["credit"]),
                                     (1, 7, 0.125) if known else (1, 0, 0))
                    self.assertEqual(cx.execute("SELECT count(*) FROM account_totals").fetchone(), (0,))
                self.assertEqual(case.db.hybrid_counts(), dict(pending=0, unresolved=0))

    def test_t023_unknown_rejects_late_success(self):
        case = self.fixture()
        case.prepare()
        msg = dict(case.finish, outcome="unresolved", status=503, usage=None)
        code, reply = case.control.rpc("finish", msg)
        self.assertEqual((code, reply["status"]), (200, "unresolved"))
        case.assert_released()
        for late in (msg, case.finish):
            self.assertEqual(case.control.rpc("finish", late)[0], 409)
        self.assertTrue(case.control.blocked)
        case.assert_unknown()
        case.account.note_success.assert_not_called()
        case.control.close()
        case.start_control("next")
        case.assert_unknown()


if __name__ == "__main__":
    unittest.main()

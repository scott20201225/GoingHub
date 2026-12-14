"""Wizard handoff on synthetic data only, without replacing the test process."""
from contextlib import ExitStack, closing
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_gateway_manager as gateway
import wb_ledger
import wb_management_storage as storage
import wb_proxy as app


class WizardDrain(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(tempfile.TemporaryDirectory())
        self.wizard = Mock()
        stack.enter_context(patch.dict(sys.modules, wb_wizard=self.wizard))
        stack.enter_context(patch.dict(os.environ, WB_UPGRADE_LAUNCH="1", WB_UPGRADE_MODE="python",
                                       WB_UPGRADE_LOCKED="0", WB_WIZARD_PENDING="1",
                                       WB_WIZARD_ENABLED="1", WB_GO_PARENT="0", WB_RESIDENT_WORKER="0"))
        self.args = SimpleNamespace(host="127.0.0.1", port=0, gateway_engine="python")
        stack.enter_context(patch.multiple(app, ACCOUNTS_DIR=root, USAGE_DIR=root,
                                           USAGE_LOG=str(Path(root, "usage.jsonl")),
                                           USAGE_BOARD=None, USAGE_DB=None, _USAGE_UPGRADE_BYTES=0,
                                           _HYBRID_SUPERVISOR=None))
        stack.enter_context(patch.object(wb_ledger, "CURRENT", None))
        self.manager = gateway.Manager(app, self.args)
        stack.enter_context(patch.object(app, "_GATEWAY_MANAGER", self.manager))

    def test_post_and_prior_request_finish_before_main_thread_handoff(self):
        events = []
        listener = Mock()
        shutdown = threading.Event()
        listener.shutdown.side_effect = shutdown.set
        listener.server_close.side_effect = lambda: events.append("listener")
        jobs = [Mock() for _ in range(4)]
        for job in jobs:
            job.is_alive.return_value = False
        self.stack.enter_context(patch.multiple(
            app, GatewayServer=Mock(return_value=listener), auth_required=Mock(return_value=False),
            log=Mock(), USAGE_BOARD=Mock(), USAGE_DB=Mock(), LOG_STORE=Mock(),
            _stop_log_writer=Mock(), SCHEDULER=jobs[0], CREDITS_REFRESHER=jobs[1],
            PRICING=jobs[2], UPDATES=jobs[3]))
        app.LOG_STORE.close.side_effect = lambda: events.append("log")
        app._stop_log_writer.side_effect = lambda: events.append("writer")
        app.USAGE_BOARD.close.side_effect = lambda: events.append("board")
        app.USAGE_DB.close.side_effect = lambda: events.append("db")

        def serve():
            self.assertTrue(self.manager.enter(listener))
            self.assertTrue(self.manager.enter(listener))
            self.assertTrue(self.manager.start_wizard())
            self.assertFalse(self.manager.start_wizard())
            self.assertFalse(self.manager.enter(listener))
            self.manager.leave()
            self.assertFalse(shutdown.is_set())
            events.append("POST flushed")
            self.manager.leave()
            self.assertTrue(shutdown.wait(2))

        def relaunch(*args):
            self.assertIs(threading.current_thread(), threading.main_thread())
            self.assertIsNone(app.USAGE_DB)
            self.assertIsNone(app.USAGE_BOARD)
            events.append("relaunch")

        listener.serve_forever.side_effect = serve
        self.wizard.relaunch.side_effect = relaunch
        self.manager.serve()
        self.assertEqual(events, ["POST flushed", "listener", "log", "writer", "board", "db", "relaunch"])
        for job in jobs:
            job.stop.assert_called_once_with()
        listener.shutdown.assert_called_once_with()
        self.wizard.relaunch.assert_called_once_with(self.args, app.ACCOUNTS_DIR, app.USAGE_DIR)
        self.wizard.fail.assert_not_called()

    def test_loopback_post_flushes_and_releases_port(self):
        server = app.GatewayServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        self.args.port = server.server_port
        replies = []
        def decide(accounts, usage, action, manager):
            if action != "start" or manager.active != 1 or not manager.start_wizard():
                raise ValueError("not admitted")
            return {"state": "running"}

        def post():
            with closing(http.client.HTTPConnection(self.args.host, self.args.port,
                                                    timeout=3)) as conn:
                conn.request("POST", "/settings/gateway/wizard", '{"action":"start"}',
                             {"Origin": "http://127.0.0.1:%d" % self.args.port,
                              "Content-Type": "application/json", "X-Panel-Token": "fixture"})
                with conn.getresponse() as reply:
                    replies.append((reply.status, json.loads(reply.read())))

        def verify(*args):
            self.assertEqual(server.fileno(), -1)
            self.assertEqual(self.manager.active, 0)
            with type(server)(server.server_address, app.Handler):
                pass

        self.wizard.decide.side_effect = decide
        self.wizard.relaunch.side_effect = verify
        # A test failure must not leave serve_forever waiting for another client.
        timer = threading.Timer(5, server.shutdown)
        timer.daemon = True
        worker = threading.Thread(target=post, daemon=True)
        with patch.object(app.PANEL, "valid", side_effect=lambda key: key == "fixture"), \
                patch.multiple(app, GatewayServer=Mock(return_value=server), USAGE_BOARD=Mock(),
                               _stop_wizard_writers=Mock(), log=Mock()):
            timer.start()
            worker.start()
            try:
                self.manager.serve()
            finally:
                timer.cancel()
                worker.join(4)
        self.assertEqual(replies, [(200, {"ok": True, "wizard": {"state": "running"}})])
        self.wizard.relaunch.assert_called_once()

    def test_timeout_preserves_listener_and_inflight_count(self):
        listener = Mock()
        m = self.manager
        m.attach(listener)
        self.assertTrue(m.enter(listener))
        with patch.object(gateway, "DRAIN_SECONDS", 0.02):
            self.assertTrue(m.start_wizard())
            with m.lock:
                self.assertTrue(m.lock.wait_for(lambda: m.state == "running", timeout=2))
        self.wizard.fail.assert_called_once_with(app.ACCOUNTS_DIR, "busy")
        self.assertEqual(m.active, 1)
        self.assertTrue(m.enter(listener))
        m.leave()
        m.leave()
        listener.shutdown.assert_not_called()
        self.assertFalse(m.wizard_ready)

    def test_ordinary_shutdown_and_interrupt_never_exec(self):
        m = self.manager
        listener = Mock()
        def serve(args):
            m.attach(listener)
            self.assertTrue(m.enter(listener))
            # Cancel before the drain thread can claim this generation.
            with m.lock:
                self.assertTrue(m.start_wizard())
                with patch.object(gateway, "DRAIN_SECONDS", 0):
                    self.assertFalse(m.await_exit())
                m.leave()
        with patch.object(app, "_serve_forever_python", side_effect=serve):
            m.serve()
        listener.shutdown.assert_not_called()
        self.wizard.relaunch.assert_not_called()
        self.wizard.fail.assert_not_called()

    def test_only_unified_python_listener(self):
        m = self.manager
        listener = Mock()
        self.assertFalse(m.start_wizard())
        m.attach(listener)
        for key, value in (("WB_UPGRADE_LAUNCH", "0"), ("WB_UPGRADE_MODE", "go"),
                           ("WB_GO_PARENT", "1"), ("WB_RESIDENT_WORKER", "1"),
                           ("WB_UPGRADE_LOCKED", "1")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                self.assertFalse(m.start_wizard())
        m.attach(listener, ["chat"])
        self.assertFalse(m.start_wizard())
        listener.shutdown.assert_not_called()

    def test_pending_neither_converts_nor_offers_legacy_upgrade(self):
        with patch.object(wb_ledger, "convert") as convert, \
                patch.object(storage.wb_settings, "set_usage_db_enabled") as save:
            for settings in ({}, {"usage_db_enabled": True}, {"usage_db_enabled": False}):
                for data in (b"", b'{"at":1}\n'):
                    Path(app.USAGE_LOG).write_bytes(data)
                    app._USAGE_UPGRADE_BYTES = 42
                    with patch.object(storage.wb_settings, "load", return_value=settings):
                        app._init_usage_index()
                        self.assertEqual(app._USAGE_UPGRADE_BYTES, 0)
                        self.assertIsNone(app.USAGE_DB)
                        app._decide_usage_upgrade(True)
                    self.assertEqual(Path(app.USAGE_LOG).read_bytes(), data)
            convert.assert_not_called()
            save.assert_not_called()

    def test_existing_sqlite_still_opens(self):
        wb_ledger.convert(app.USAGE_DIR, accounts=app.ACCOUNTS_DIR)
        with patch.object(wb_ledger, "convert") as convert:
            app._init_usage_index()
            try:
                self.assertIsNotNone(app.USAGE_DB)
                self.assertIs(app.USAGE_DB, wb_ledger.store(app.USAGE_LOG))
                self.assertEqual(app._USAGE_UPGRADE_BYTES, 0)
                convert.assert_not_called()
            finally:
                app.USAGE_DB.close()


if __name__ == "__main__":
    unittest.main()

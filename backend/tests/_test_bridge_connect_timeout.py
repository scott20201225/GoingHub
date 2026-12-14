# -*- coding: utf-8 -*-
"""Regression tests for Issue #63: bridge CONNECT socket.timeout must not disable the bridge.

Run with: python tests/_test_bridge_connect_timeout.py
"""
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import wb_upstream_pool


class _DummyBridgeServer:
    def __init__(self, handler):
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self._sock.settimeout(0.2)
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handler(conn)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


class BridgeConnectTimeoutTests(unittest.TestCase):
    def test_connect_recv_timeout_sets_bridge_unavailable_false(self):
        release = threading.Event()

        def stall_after_connect(conn):
            try:
                conn.recv(4096)
            except OSError:
                return
            release.wait(1.0)

        srv = _DummyBridgeServer(stall_after_connect)
        try:
            conn = wb_upstream_pool._PooledHTTPSConnection("example.com", 443, timeout=0.15)
            route = {
                "route": "bridge",
                "bridge_address": ("127.0.0.1", srv.port),
                "bridge_secret": "test-secret",
            }
            with self.assertRaises(wb_upstream_pool.TlsBridgeConnectError) as ctx:
                conn._connect_via_tls_bridge(route, "example.com", 443)
            self.assertEqual(ctx.exception.reason, "bridge_connect_timeout")
            self.assertFalse(ctx.exception.bridge_unavailable)

            # Auto mode fallback must keep the healthy bridge enabled.
            decision = {"mode": "auto", "route": "bridge", "external": False}
            with mock.patch.object(wb_upstream_pool, "_mark_bridge_unavailable") as mark_spy:
                fallback = wb_upstream_pool._fallback_after_bridge_connect(
                    decision, ctx.exception, "https", "example.com", None
                )
            mark_spy.assert_not_called()
            self.assertEqual(fallback["route"], "python")
            self.assertEqual(fallback["reason"], "bridge_connect_timeout")
        finally:
            release.set()
            srv.close()

    def test_connect_eof_still_marks_bridge_unavailable_true(self):
        def close_immediately(conn):
            try:
                conn.recv(4096)
            except OSError:
                pass

        srv = _DummyBridgeServer(close_immediately)
        try:
            conn = wb_upstream_pool._PooledHTTPSConnection("example.com", 443, timeout=1.0)
            route = {
                "route": "bridge",
                "bridge_address": ("127.0.0.1", srv.port),
                "bridge_secret": "test-secret",
            }
            with self.assertRaises(wb_upstream_pool.TlsBridgeConnectError) as ctx:
                conn._connect_via_tls_bridge(route, "example.com", 443)
            self.assertEqual(ctx.exception.reason, "bridge_local_io")
            self.assertTrue(ctx.exception.bridge_unavailable)
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()

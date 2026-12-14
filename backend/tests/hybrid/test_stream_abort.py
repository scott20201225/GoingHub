"""T018/T019: one direct Python chat at a time, isolated loopback only."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest

if __package__:
    from .test_compatibility import AUTH, CHAT, KEY, MODEL, events, request, sandbox
else:
    from test_compatibility import AUTH, CHAT, KEY, MODEL, events, request, sandbox


PATH = "/v1/chat/completions"
SETTINGS = {"api_keys": [{"id": "k_test_1", "key": KEY, "realm": "cn",
                          "enabled": True, "concurrency_limit": 1}]}


def check_worker():
    """Run in the isolated subprocess so importing wb_proxy uses synthetic paths."""
    from wb_proxy import Handler

    watch = Handler._ChatDisconnect
    check = unittest.TestCase()
    client, peer = socket.socketpair()
    upstream, remote = socket.socketpair()
    with client, peer, upstream, remote:
        remote.settimeout(1)
        fp = SimpleNamespace(raw=SimpleNamespace(_sock=upstream))
        old = SimpleNamespace(fp=fp, will_close=False)
        with watch(client, old) as first:
            worker = watch._worker
            check.assertTrue(worker.is_alive())
            # Simulate the pool detaching a completed response and lending
            # its socket to a new request just before the old client closes.
            old.fp = None
            other, other_peer = socket.socketpair()
            current = SimpleNamespace(fp=SimpleNamespace(raw=fp.raw), will_close=False)
            with other, other_peer, watch(other, current) as second:
                check.assertIs(watch._worker, worker)
                peer.close()
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    with watch._lock:
                        if first not in watch._active:
                            break
                    time.sleep(.01)
                else:
                    check.fail("poller did not observe old client EOF")
                check.assertFalse(first.cancelled)
                check.assertFalse(second.cancelled)
                upstream.sendall(b"ok")
                check.assertEqual(remote.recv(2), b"ok")
        worker.join(timeout=1)
        check.assertFalse(worker.is_alive())
        check.assertFalse(watch._active)
        check.assertIsNone(watch._worker)


class StreamAbort(unittest.TestCase):
    def test_worker_sharing_idle_exit_and_pooled_reuse(self):
        with sandbox("python") as (gw, _):
            env = dict(gw.env, ACCOUNTS_DIR=gw.acc_dir, WB_PROXY_USAGE_DIR=gw.usage_dir)
            env["PYTHONPATH"] += os.pathsep + str(Path(__file__).resolve().parent)
            subprocess.run([sys.executable, "-B", "-c",
                            "from test_stream_abort import check_worker; check_worker()"],
                           cwd=gw.repo_dir, env=env, timeout=12, check=True)

    def check_disconnect(self, mode, first_content):
        with sandbox("python", settings=SETTINGS, overrides={
                "WB_CHAT_SLOT_WAIT": "0.25", "WB_MAX_CONCURRENT_CHAT": "1"}) as (gw, up), gw:
            body = {"model": MODEL, "stream": True,
                    "messages": [{"role": "user", "content": f"[mock:{mode}] disconnect"}]}
            with closing(http.client.HTTPConnection(gw.host, gw.port, timeout=4)) as conn:
                conn.request("POST", PATH, json.dumps(body), {"Content-Type": "application/json", **AUTH})
                with conn.getresponse() as res:
                    self.assertEqual(res.status, 200)
                    if first_content:
                        for line in res:
                            if b"long-stream-start-" in line:
                                break
                        else:
                            self.fail("missing initial content")
                    # Let the handler enter the next blocking upstream read.
                    time.sleep(.15)
                    start = time.perf_counter()
            while time.perf_counter() - start < 2:
                calls = up.state.snapshot()["calls"]
                if calls and events(gw):
                    break
                time.sleep(.02)
            else:
                self.fail("upstream or ledger still pending two seconds after disconnect")
            call, = calls
            self.assertTrue(call["cancelled"])
            self.assertLess(call["cancelled_at"] - start, 2)
            self.assertEqual(call["emitted_content"], first_content)
            self.assertEqual(events(gw), [("cn", "client_aborted", 0, 0)])
            self.assertEqual(request(gw, PATH, CHAT, AUTH)[0], 200)
            self.assertEqual([r[1] for r in events(gw)], ["client_aborted", "completed"])
            self.assertEqual(up.state.snapshot()["total_calls"], 2)

    def test_disconnect_after_content_during_comments(self):
        self.check_disconnect("long:duration_ms=6000,heartbeat_ms=150", True)

    def test_disconnect_while_waiting_for_first_content(self):
        self.check_disconnect("hang_until_cancel:max_s=6", False)


if __name__ == "__main__":
    unittest.main()

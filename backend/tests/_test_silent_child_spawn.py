# -*- coding: utf-8 -*-
"""Offline tests: console child processes stay hidden under pythonw (Windows).

The watchdog chain is `task -> pythonw keepalive -> pythonw wb_proxy ->
wb-gateway`. A console-subsystem child started from a console-less parent
gets a new visible console window unless CREATE_NO_WINDOW is passed explicitly
(piped stdio does not prevent it). These tests pin the flag helper and the
spawn sites without launching any real child process.
"""
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
_TMP = tempfile.mkdtemp(prefix="wb-silent-child-")
os.environ.setdefault("ACCOUNTS_DIR", os.path.join(_TMP, "accounts"))
os.environ.setdefault("WB_PROXY_USAGE_DIR", _TMP)
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)

import wb_gateway_supervisor as supervisor  # noqa: E402
import wb_image_format as image_format  # noqa: E402
import wb_raccoon_claim_agent as claim_agent  # noqa: E402


def _fake_ctypes(console_window):
    k32 = types.SimpleNamespace()

    def get_console_window():
        return console_window

    get_console_window.restype = None
    k32.GetConsoleWindow = get_console_window
    return types.SimpleNamespace(
        c_void_p=int,
        windll=types.SimpleNamespace(kernel32=k32))


class ConsoleChildFlagsTests(unittest.TestCase):
    def test_non_windows_returns_zero(self):
        with mock.patch.object(os, "name", "posix"):
            self.assertEqual(supervisor._console_child_flags(), 0)

    def test_windows_without_console_returns_create_no_window(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.dict(sys.modules, {"ctypes": _fake_ctypes(0)}):
            self.assertEqual(supervisor._console_child_flags(),
                             getattr(subprocess, "CREATE_NO_WINDOW",
                                     0x08000000))

    def test_windows_with_console_keeps_shared_console(self):
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.dict(sys.modules, {"ctypes": _fake_ctypes(12345)}):
            self.assertEqual(supervisor._console_child_flags(), 0)

    def test_ctypes_failure_falls_back_to_zero(self):
        broken = types.SimpleNamespace()
        with mock.patch.object(os, "name", "nt"), \
             mock.patch.dict(sys.modules, {"ctypes": broken}):
            self.assertEqual(supervisor._console_child_flags(), 0)


class ImageFormatFlagsTests(unittest.TestCase):
    def test_creation_flags_off_windows(self):
        with mock.patch.object(image_format.os, "name", "posix"):
            self.assertEqual(image_format._creation_flags(), 0)

    def test_creation_flags_on_windows(self):
        with mock.patch.object(image_format.os, "name", "nt"):
            self.assertEqual(image_format._creation_flags(),
                             getattr(subprocess, "CREATE_NO_WINDOW",
                                     0x08000000))


class RaccoonClaimSpawnTests(unittest.TestCase):
    def _run_claim(self, console_window):
        captured = {}

        class FakeProc(object):
            returncode = 0
            stdout = json.dumps({"accounts": [{"stage": "already_claimed"}]})
            stderr = ""

        def fake_run(args, **kwargs):
            captured["args"] = args
            captured.update(kwargs)
            return FakeProc()

        old_python = claim_agent.DEFAULT_PYTHON
        old_exe = claim_agent.DEFAULT_EXECUTABLE
        claim_agent.DEFAULT_PYTHON = sys.executable
        claim_agent.DEFAULT_EXECUTABLE = ""
        try:
            with mock.patch.object(os, "name", "nt"), \
                 mock.patch.dict(sys.modules,
                                 {"ctypes": _fake_ctypes(console_window)}), \
                 mock.patch.object(subprocess, "run", fake_run):
                result = claim_agent._claim_via_subprocess(
                    _TMP, "1", True, profiles=None)
        finally:
            claim_agent.DEFAULT_PYTHON = old_python
            claim_agent.DEFAULT_EXECUTABLE = old_exe
        return result, captured

    def test_claim_subprocess_hidden_without_console(self):
        result, captured = self._run_claim(0)
        self.assertTrue(result["ok"])
        self.assertEqual(captured.get("creationflags"),
                         getattr(subprocess, "CREATE_NO_WINDOW",
                                 0x08000000))

    def test_claim_subprocess_inherits_console_when_present(self):
        result, captured = self._run_claim(12345)
        self.assertTrue(result["ok"])
        self.assertEqual(captured.get("creationflags"), 0)


if __name__ == "__main__":
    unittest.main()

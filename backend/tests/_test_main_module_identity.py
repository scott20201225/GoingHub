"""Offline regression for gateway identity and settings-directory precedence."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "backend"

_SITECUSTOMIZE = """
import os
from pathlib import Path
import sys


def deny_network(event, args):
    if event in ("socket.getaddrinfo", "socket.connect"):
        # The normal launcher probe treats OSError as no listener.
        raise OSError("offline gateway identity test")
    if event == "socket.bind":
        raise AssertionError("test must stop before opening a listener")


sys.addaudithook(deny_network)

if os.environ.get("WB_MAIN_CLI") == "1":
    import wb_data_backup

    def check_before_pending_restore(roots):
        import wb_pricing
        import wb_realm_fallback as fallback
        import wb_stats_alias as aliases

        a = os.environ["ACCOUNTS_DIR"]
        b = os.environ["WB_MAIN_B"]
        c = os.environ["WB_MAIN_C"]
        gateway = sys.modules["__main__"]
        assert sys.modules["wb_proxy"] is gateway
        assert a != b and gateway.ACCOUNTS_DIR == b
        assert roots["accounts"] == Path(b)
        sentinel = object()
        gateway.POOL = sentinel
        assert fallback._proxy() is gateway
        assert fallback._proxy().POOL is sentinel
        assert wb_pricing.gateway_module() is gateway
        assert fallback.chain() == {"cn": ["codearts"]}
        assert aliases.canonical("fixture") == "from-b"
        assert fallback.chain(c) == {"intl": ["cn"]}
        assert aliases.canonical("fixture", c) == "from-c"
        print("WB identity validated")
        raise SystemExit(0)

    wb_data_backup.apply_pending = check_before_pending_restore
"""

_EMBEDDED = """
import os
import sys
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch

import wb_pricing
import wb_realm_fallback as fallback
import wb_stats_alias as aliases

# Synthetic name collisions only, never act like a real gateway.
host = sys.modules["__main__"]
host.ACCOUNTS_DIR = os.environ["WB_MAIN_C"]
host.open_upstream_with_fallback = Mock()
host.curated_live_sources = Mock()
host.log = Mock()

assert "wb_proxy" not in sys.modules
assert fallback.chain() == {"cn": ["intl"]}
assert aliases.canonical("fixture") == "from-a"
fallback.log("no gateway")
with patch.dict(os.environ):
    del os.environ["ACCOUNTS_DIR"]
    assert fallback.chain() == {}
    assert aliases.canonical("fixture") == "fixture"
assert "wb_proxy" not in sys.modules

partial = ModuleType("wb_proxy")
partial.ACCOUNTS_DIR = os.environ["WB_MAIN_B"]
partial.log = Mock()
with patch.dict(sys.modules, {"wb_proxy": partial}):
    assert fallback.chain() == {"cn": ["intl"]}
    assert aliases.canonical("fixture") == "from-a"
    fallback.log("not fully defined")
    partial.log.assert_not_called()
    with patch("builtins.__import__", wraps=__import__) as imported:
        for resolver in (fallback._proxy, wb_pricing.gateway_module):
            with TestCase().assertRaisesRegex(RuntimeError, "not fully initialized"):
                resolver()
    assert not any(call.args[0] == "wb_proxy" for call in imported.call_args_list)
assert "wb_proxy" not in sys.modules

if sys.argv[1] == "import":
    import wb_proxy as gateway
elif sys.argv[1] == "fallback":
    gateway = fallback._proxy()
else:
    gateway = wb_pricing.gateway_module()
assert gateway is sys.modules["wb_proxy"] and gateway is not host
assert gateway.ACCOUNTS_DIR == os.environ["ACCOUNTS_DIR"]
assert fallback._proxy() is wb_pricing.gateway_module() is gateway
with patch.object(gateway, "ACCOUNTS_DIR", os.environ["WB_MAIN_B"]):
    assert fallback.chain() == {"cn": ["codearts"]}
    assert aliases.canonical("fixture") == "from-b"
    assert fallback.chain(host.ACCOUNTS_DIR) == {"intl": ["cn"]}
    assert aliases.canonical("fixture", host.ACCOUNTS_DIR) == "from-c"
with patch.object(gateway, "log") as logged:
    fallback.log("canonical gateway")
    logged.assert_called_once_with("canonical gateway")
host.log.assert_not_called()
host.open_upstream_with_fallback.assert_not_called()
host.curated_live_sources.assert_not_called()
print("WB identity validated")
"""


class MainModuleIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="wb-main-hook-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT")
                    if key in os.environ}
        self.env.update(
            PYTHONPATH=os.pathsep.join((str(root), str(ROOT))),
            PYTHONIOENCODING="utf-8",
            HOME=str(root), USERPROFILE=str(root),
            LOCALAPPDATA=str(root), APPDATA=str(root),
            WB_PROXY_USAGE_DIR=str(root / "usage"),
            WB_SUBBRIDGE_DATA_DIR=str(root / "subbridge"),
        )
        for key, directory, chain in (
                ("ACCOUNTS_DIR", "a", "cn>intl"),
                ("WB_MAIN_B", "b", "cn>codearts"),
                ("WB_MAIN_C", "c", "intl>cn")):
            path = root / directory
            path.mkdir()
            (path / "settings.json").write_text(json.dumps({
                "realm_fallback_chain": chain,
                "stats_model_aliases": {"fixture": "from-" + directory},
            }), encoding="utf-8")
            self.env[key] = str(path)
        (root / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")

    def _run(self, *args):
        proc = subprocess.run([sys.executable, "-s", "-B", *args], cwd=ROOT,
                              env=self.env, capture_output=True,
                              encoding="utf-8", timeout=45)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("WB identity validated", proc.stdout)

    def _run_entrypoint(self, *args):
        self.env["WB_MAIN_CLI"] = "1"
        self._run(*args, "--host", "127.0.0.1", "--port", "0",
                  "--accounts-dir", self.env["WB_MAIN_B"])

    def test_module_entrypoint_uses_cli_directory(self):
        self._run_entrypoint("-m", "wb_proxy")

    def test_script_entrypoint_uses_cli_directory(self):
        self._run_entrypoint("wb_proxy.py")

    def test_embedded_identity_and_lazy_import(self):
        for source in ("import", "fallback", "pricing"):
            with self.subTest(source=source):
                self._run("-c", _EMBEDDED, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
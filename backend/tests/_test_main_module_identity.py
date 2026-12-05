"""Issue #79 回归测试：以 __main__ 启动（python -m wb_proxy / python wb_proxy.py）时
辅助模块不能再重复 import 一份 POOL=None 的 wb_proxy 副本。

全部离线运行，不绑端口、不启线程、不发网络请求。
"""
import os
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import wb_proxy
import wb_realm_fallback
import wb_stats_alias

_SITECUSTOMIZE = """
import os
import sys

if os.environ.get("WB_VERIFY_MAIN_HOOK") == "1":
    _orig_exit = sys.exit

    def _checked_exit(code=0):
        import wb_realm_fallback
        import wb_stats_alias

        main_mod = sys.modules["__main__"]
        assert sys.modules.get("wb_proxy") is main_mod, (
            sys.modules.get("wb_proxy"),
            main_mod,
        )
        sentinel = object()
        main_mod.POOL = sentinel
        assert wb_realm_fallback._proxy() is main_mod
        assert wb_realm_fallback._proxy().POOL is sentinel
        assert wb_realm_fallback._accounts_dir() == main_mod.ACCOUNTS_DIR
        assert wb_stats_alias._accounts_dir() == main_mod.ACCOUNTS_DIR
        return _orig_exit(code)

    sys.exit = _checked_exit
"""


class MainModuleIdentityTests(unittest.TestCase):
    def _run_entrypoint(self, argv):
        with tempfile.TemporaryDirectory(prefix="wb-main-hook-") as hook_dir:
            with open(os.path.join(hook_dir, "sitecustomize.py"), "w",
                      encoding="utf-8") as fh:
                fh.write(_SITECUSTOMIZE)
            env = dict(os.environ)
            env.pop("ACCOUNTS_DIR", None)
            env["WB_VERIFY_MAIN_HOOK"] = "1"
            env["PYTHONPATH"] = (
                hook_dir + os.pathsep + env["PYTHONPATH"]
                if env.get("PYTHONPATH") else hook_dir
            )
            proc = subprocess.run(
                [sys.executable, *argv, "--help"],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_python_m_wb_proxy_binds_wb_proxy_to_main(self):
        self._run_entrypoint(["-m", "wb_proxy"])

    def test_python_script_wb_proxy_binds_wb_proxy_to_main(self):
        self._run_entrypoint(["wb_proxy.py"])

    def test_helpers_prefer_main_even_without_wb_proxy_alias(self):
        logged = []
        fake_main = types.SimpleNamespace(
            ACCOUNTS_DIR="/tmp/fake-accounts",
            open_upstream_with_fallback=lambda *a, **kw: None,
            log=lambda msg: logged.append(msg),
        )
        old_main = sys.modules.get("__main__")
        old_proxy = sys.modules.pop("wb_proxy", None)
        old_env = os.environ.pop("ACCOUNTS_DIR", None)
        sys.modules["__main__"] = fake_main
        try:
            self.assertIs(wb_realm_fallback._proxy(), fake_main)
            self.assertEqual(wb_realm_fallback._accounts_dir(), "/tmp/fake-accounts")
            self.assertEqual(wb_stats_alias._accounts_dir(), "/tmp/fake-accounts")
            wb_realm_fallback.log("hello-main")
            self.assertEqual(logged, ["hello-main"])
        finally:
            if old_main is not None:
                sys.modules["__main__"] = old_main
            if old_proxy is not None:
                sys.modules["wb_proxy"] = old_proxy
            if old_env is not None:
                os.environ["ACCOUNTS_DIR"] = old_env


if __name__ == "__main__":
    unittest.main(verbosity=2)

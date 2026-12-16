"""Offline recovery and atomic publication, no live gateway required."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
import wb_ledger
import wb_wizard as wizard


class WizardState(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.a = Path(work.name) / "accounts"
        self.u = Path(work.name) / "usage"
        self.a.mkdir()
        self.u.mkdir()
        self.log = self.u / "usage.jsonl"
        self.db = self.u / wb_ledger.NAME
        self.job = "a" * 24
        self.state = dict(wizard._offer(self.a, self.u, {"api_keys": []}),
                          state="running", job=self.job)

    def test_fresh_or_go(self):
        self.assertIsNone(wizard.plan(self.a, self.u, {}, None))
        self.assertIsNone(wizard.plan(self.a, self.u, {"gateway_engine": "go"}, None))
        self.assertFalse(wizard._path(self.a).exists())

    def test_docker_exec_handoff(self):
        wizard._write(self.a, self.state)
        with patch.dict(os.environ, WB_DOCKER_UPGRADE="1", WB_GATEWAY_ENGINE="python"):
            with patch.object(wizard, "os", wraps=os) as platform:
                platform.name = "posix"
                platform.environ = os.environ
                platform.execve.return_value = None
                wizard.relaunch(SimpleNamespace(port=8788, lan=True), self.a, self.u)
                _, cmd, env = platform.execve.call_args.args
            self.assertIn("--lan", cmd)
            self.assertNotIn("WB_GATEWAY_ENGINE", env)
            self.assertEqual(env["WB_WIZARD_HANDOFF"], self.job)
            with patch.dict(os.environ, env, clear=True), patch.object(wizard, "_run") as run:
                wizard.plan(self.a, self.u, {}, None)
                run.assert_called_once()
            env.pop("WB_WIZARD_HANDOFF")
            with patch.dict(os.environ, env, clear=True), patch.object(wizard, "_run") as run:
                wizard.plan(self.a, self.u, {}, None)
                run.assert_not_called()
                self.assertEqual(wizard._read(self.a)["reason"], "interrupted")

    def test_interrupted_or_rejected_parent(self):
        for status, marker in [("running", ""), ("done", self.job)]:
            wizard._write(self.a, dict(self.state, state=status))
            with patch.dict(os.environ, WB_WIZARD_RECOVERY=marker, WB_WIZARD_HANDOFF=""):
                self.assertEqual(wizard.plan(self.a, self.u, {}, None)[0], "python")
                self.assertEqual(wizard._read(self.a)["state"], "failed")
                self.assertFalse(self.db.exists())

    def test_totals_must_match_before_publish(self):
        original = b'{"at":123,"total_tokens":6,"credit":1.2}\n'
        self.log.write_bytes(original)
        expected = wb_ledger.measure_upgrade(self.u)
        for field in expected:
            with self.assertRaisesRegex(ValueError, "totals changed"):
                wb_ledger.convert(self.u, expected=dict(expected, **{field: expected[field]+1}))
            self.assertFalse(self.db.exists())
            self.assertEqual(self.log.read_bytes(), original)

    def test_failed_conversion_preserves_journal(self):
        original = b'{"at":123,"total_tokens":6,"credit":1.2}\n'
        self.log.write_bytes(original)
        with patch.object(wizard.gate, "_probe", return_value="ready"), \
                patch("wb_upgrade_backup.ensure", return_value="verified.zip"), \
                patch("wb_upgrade_progress.serving"), \
                patch.object(wb_ledger, "convert", side_effect=OSError("disk full")):
            self.assertEqual(wizard._run(self.a, self.u, self.state, ("127.0.0.1", 0))[0], "python")
        self.assertEqual(wizard._read(self.a)["reason"], "conversion")
        self.assertEqual(self.log.read_bytes(), original)
        self.assertFalse(self.db.exists())

    def test_convert_python_and_confirmed_persistence(self):
        self.log.write_bytes(b'{"at":123,"total_tokens":9,"credit":0.5}\n')
        py_state = dict(self.state, target="python")
        with patch("wb_upgrade_backup.ensure", return_value="verified.zip"), \
                patch("wb_upgrade_progress.serving"), \
                patch.object(wizard.gate, "_probe") as probe:
            res = wizard._run(self.a, self.u, py_state, ("127.0.0.1", 0))
            probe.assert_not_called()
        self.assertEqual(res, ("python", "rollback", "verified.zip"))
        self.assertTrue(self.db.is_file())
        self.assertTrue(wizard._read(self.a).get("converted_jsonl"))
        self.assertEqual((wizard.gate._control(self.a) / "next-engine").read_text(encoding="utf8"), "python")
        self.assertEqual(wizard._read(self.a)["state"], "done")
        # Re-running offline wizard on existing SQLite must record converted_jsonl=False.
        sq_state = dict(wizard._offer(self.a, self.u, {"api_keys": []}), state="running", job="b" * 24, target="go")
        with patch.object(wizard.gate, "_probe", return_value="ready"), \
                patch("wb_upgrade_backup.ensure", return_value="verified2.zip"), \
                patch("wb_upgrade_progress.serving"):
            res2 = wizard._run(self.a, self.u, sq_state, ("127.0.0.1", 0))
        self.assertEqual(res2[0], "go")
        self.assertFalse(wizard._read(self.a).get("converted_jsonl"))
        # Duplicate conversion via convert_python must be rejected.
        with patch.dict(os.environ, WB_WIZARD_ENABLED="1", WB_UPGRADE_MODE="python", WB_UPGRADE_LOCKED="0"):
            wizard._write(self.a, dict(self.state, state="offer"))
            with self.assertRaisesRegex(ValueError, "already sqlite"):
                wizard.decide(self.a, self.u, "convert_python", None)
        # Server confirmation persists across version/browser changes.
        self.assertFalse(wizard.is_confirmed(self.a)[0])
        wizard.write_confirmed(self.a, "python", "sqlite")
        self.assertEqual(wizard.is_confirmed(self.a), (True, "python"))

"""Windows overlay acceptance: python -B tests/hybrid/check_overlay.py

Use a local v2.6.1 tag, the current portable file list and a private copy of
the built gateway. The original launcher name is exercised via cmd.exe, with
the test interpreter on PATH in place of a bundled CPython distribution.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

if __package__:
    from . import test_wizard_flow as flow
else:
    import test_wizard_flow as flow

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "release"))
try:
    from release_tools import source_path
finally:
    sys.path.pop(0)

BAT = "start-wb-proxy-visible.bat"


def managed(text):
    for line in text.splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        path = Path(name)
        if (path.anchor or ".." in path.parts or
                path.parts[0].lower() in {"accounts", "usage", "subbridge-data"}):
            raise ValueError(f"unsafe portable entry: {name}")
        yield name


@unittest.skipUnless(os.name == "nt", "requires Windows batch launchers")
class Overlay(flow.WizardFlow):
    """Reuse both migration cases, restart checks and the keep/review case."""

    @classmethod
    def setUpClass(cls):
        # Snapshot the tag once, before the per-test environment patches.
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.archive = Path(temp.name) / "old.zip"
        subprocess.run(["git", "archive", "--format=zip", "-o", str(cls.archive), "v2.6.1"],
                       cwd=ROOT, check=True, timeout=45)

    def fixture(self, storage):
        self.install = self.base / "WB Proxy (overlay)"
        self.install.mkdir()
        with zipfile.ZipFile(self.archive) as old:
            for name in managed(old.read("release/portable.txt").decode("utf-8-sig")):
                old.extract(name, self.install)
        self.assertTrue((self.install / BAT).is_file())
        self.assertFalse((self.install / "wb_upgrade.py").exists())
        self.a, self.u = self.install / "accounts", self.install / "usage"
        self.a.mkdir()
        self.u.mkdir()
        self.cfg = self.a / "settings.json"
        self.journal, self.db = self.u / "usage.jsonl", self.u / "ledger.sqlite3"
        env = super().fixture("jsonl")
        self.storage = storage
        if storage == "sqlite":
            # Only the archived implementation is importable in this interpreter.
            subprocess.run([sys.executable, "-B", "-c",
                            "import wb_ledger; wb_ledger.convert('usage', accounts='accounts')"],
                           cwd=self.install, env=env, check=True, timeout=30)
            self.journal.unlink()
            rows, markers, _ = flow.ledger_rows(self.db)
            self.assertEqual(rows, self.history)
            self.assertEqual(markers, [])

        self.notes = [self.install / "local notes.txt", self.a / "local.txt", self.u / "local.txt"]
        for note in self.notes:
            note.write_bytes(b"user-owned\n")
        before = {p: p.read_bytes() for p in self.install.rglob("*") if p.is_file()}
        entries = set(managed((ROOT / "release/portable.txt").read_text(encoding="utf-8-sig")))
        for name in entries:
            target = self.install / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path(ROOT, name), target)
        binary = self.install / "bin" / "wb-gateway.exe"
        binary.parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "bin" / binary.name, binary)
        for path, content in before.items():
            if path.relative_to(self.install).as_posix() not in entries:
                self.assertEqual(path.read_bytes(), content, str(path))
        self.assertTrue((self.install / "wb_upgrade.py").is_file())
        self.assertFalse((self.u / ".wb-gateway.lock").exists())

        # Let the launcher discover its own accounts, usage and binary.
        env.pop("ACCOUNTS_DIR")
        env.pop("WB_PROXY_USAGE_DIR")
        system = Path(os.environ["SystemRoot"]) / "System32"
        env.update(PATH=os.pathsep.join(map(str, (Path(sys.executable).parent, system))),
                   PATHEXT=".COM;.EXE;.BAT;.CMD", COMSPEC=str(system / "cmd.exe"),
                   WB_SUBBRIDGE_DATA_DIR=str(self.install / "subbridge-data"), API_KEY="")
        return env

    @contextmanager
    def server(self, env):
        args = [env["COMSPEC"], "/d", "/c", BAT, str(self.port)]
        log = self.base / "overlay.log"
        with log.open("wb") as out, subprocess.Popen(
                args, cwd=self.install, env=env, stdin=subprocess.DEVNULL,
                stdout=out, stderr=out, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            self.proc = proc
            try:
                yield
            finally:
                try:
                    if proc.poll() is None:
                        health = flow.request(self, "/health")[1]
                        auth = self.login("go" if health.get("autonomous") else "python")
                        self.assertEqual(flow.request(self, "/shutdown", {}, auth)[0], 200)
                    self.assertEqual(proc.wait(timeout=20), 0)
                finally:
                    if proc.poll() is None:
                        # Only the cmd.exe tree created by this case.
                        subprocess.run([str(Path(env["COMSPEC"]).with_name("taskkill.exe")),
                                        "/PID", str(proc.pid), "/T", "/F"],
                                       stdout=subprocess.DEVNULL, timeout=10)
                        proc.wait(timeout=10)
        for note in self.notes:
            self.assertEqual(note.read_bytes(), b"user-owned\n")
        self.assertEqual(json.loads(self.cfg.read_bytes())["api_keys"][0]["key"], flow.auto.KEY)
        self.assertEqual(json.loads((self.a / (flow.UID + ".json")).read_bytes())["uid"], flow.UID)


if __name__ == "__main__":
    unittest.main(verbosity=2)

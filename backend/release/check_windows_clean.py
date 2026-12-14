"""Verify a clean Windows ZIP against its source ZIP, then exercise its launcher."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import zipfile


def verify(source, clean):
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(source) as old, zipfile.ZipFile(clean) as new:
        prefix = "WorkBuddy2API/internal/"
        entries = {prefix + path for path in old.namelist()}
        entries.update(("WorkBuddy2API/WorkBuddy2API.exe", "WorkBuddy2API/data/"))
        assert len(entries) == len(new.namelist()) and entries == set(new.namelist())
        for path in old.namelist():
            assert old.read(path) == new.read(prefix + path), path
        if sys.platform != "win32":
            return
        new.extractall(tmp)
        root = (Path(tmp) / "WorkBuddy2API").rename(Path(tmp) / "便携版 (test) & spaces")
        env = {k: v for k, v in os.environ.items()
               if k.upper() in ("WINDIR", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC")}
        env.update(TEMP=tmp, TMP=tmp, USERPROFILE=tmp, HOME=tmp, WB_PROXY_CATALOG_REMOTE="off")

        def check():
            return subprocess.run([str(root / "WorkBuddy2API.exe"), "--check"], cwd=tmp,
                                  env=env, capture_output=True, timeout=20)

        result = check()
        assert result.returncode == 0 and b"empty" in result.stdout, result
        assert not list((root / "data").iterdir())
        (root / "accounts").mkdir()
        (root / "data/usage").mkdir()
        result = check()
        assert result.returncode != 0 and b"conflicting data" in result.stderr, result
        assert not (root / "data/accounts").exists()


if __name__ == "__main__":
    verify(*sys.argv[1:])
    print("Windows portable layout verified")

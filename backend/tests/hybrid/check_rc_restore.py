"""Offline Docker RC checks. Only the upgrade ZIP crosses to the restore volumes."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

import check_docker_upgrade as fixture


def seed(data, storage):
    fixture.seed(data["accounts"], data["usage"], storage)
    bridge = data["subbridge-data"]
    assert not any(bridge.iterdir())
    (bridge / "rc-fixture.txt").write_bytes(b"offline subscription fixture\n")


def verify(data):
    import wb_ledger

    accounts, usage = data["accounts"], data["usage"]
    account = json.loads((accounts / (fixture.UID + ".json")).read_bytes())
    assert account["uid"] == fixture.UID and account["realm"] == "cn"
    assert account["accessToken"] == account["refreshToken"] == "fixture-only"
    cfg = json.loads((accounts / "settings.json").read_bytes())
    assert [(k["id"], k["key"]) for k in cfg["api_keys"]] == [("fixture", "fixture-local-key")]
    assert (data["subbridge-data"] / "rc-fixture.txt").read_bytes() == b"offline subscription fixture\n"
    assert not (usage / "usage.jsonl").exists()
    fixture.check_history(usage, "sqlite")
    # validate() reads immutable files. Snapshot committed WAL pages as well.
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / wb_ledger.NAME
        with closing(sqlite3.connect((usage / wb_ledger.NAME).as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(snapshot)) as dst:
                src.backup(dst)
                assert dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                assert dst.execute("SELECT account, sum(total_tokens) FROM account_totals "
                                   "GROUP BY account").fetchall() == [(fixture.UID, 17)]
        meta = wb_ledger.validate(snapshot)
        assert (meta["rows"], meta["requests"], meta["tokens"], meta["credit"]) == (1, 1, 17, .125)


def export(data, archive):
    import wb_data_backup as backup
    import wb_wizard

    verify(data)
    directory = data["accounts"] / backup.CONTROL / "upgrade"
    # The initial offer and the confirmed upgrade can create different ZIPs.
    state = wb_wizard._read(data["accounts"])
    assert state["state"] == "closed" and Path(state["backup"]).name == state["backup"]
    original = directory / state["backup"]
    assert original.stem == "upgrade-initial-" + hashlib.sha256(original.read_bytes()).hexdigest()
    with original.open("rb") as source, archive.open("xb") as target:
        shutil.copyfileobj(source, target)


def schedule(data, storage, archive):
    import wb_data_backup as backup

    for root in data.values():
        assert not any(root.iterdir())
        (root / "stale.txt").write_bytes(b"must be replaced")
    with archive.open("rb") as source:
        ready = backup.stage(data, source, archive.stat().st_size)
    assert ready["phase"] == "ready" and ready["groups"] == list(backup.GROUPS)
    assert ready["storage"] == ("legacy" if storage == "jsonl" else "sqlite")
    convert = True if storage == "jsonl" else None
    pending = backup.choose(data, ready["id"], True, convert_sqlite=convert)
    assert pending["phase"] == "pending"
    (archive.parent / "restore-id").write_text(ready["id"])


def restored(data, archive, restart):
    import wb_data_backup as backup

    state = backup.status(data)
    assert state["phase"] == "restored" and state["id"] == (archive.parent / "restore-id").read_text()
    assert all(not (root / "stale.txt").exists() for root in data.values())
    verify(data)
    marker = data["subbridge-data"] / "after-restore.txt"
    if restart:
        assert marker.read_text() == state["id"]
    else:
        with marker.open("x") as output:
            output.write(state["id"])


if __name__ == "__main__":
    assert os.environ.get("WB_DOCKER_FIXTURE") == "isolated-ci"
    import wb_data_backup

    stage, storage = sys.argv[1:]
    assert storage in ("jsonl", "sqlite")
    roots = wb_data_backup.roots("/app/accounts", "/app/usage")
    path = Path("/transfer/upgrade.zip")
    if stage == "seed":
        seed(roots, storage)
    elif stage == "export":
        export(roots, path)
    elif stage == "schedule":
        schedule(roots, storage, path)
    else:
        assert stage in ("restored", "restarted")
        restored(roots, path, stage == "restarted")

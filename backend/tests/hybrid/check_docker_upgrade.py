"""Linux CI only. Run inside throwaway --network none containers via stdin."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import zipfile

WIZARD = "/settings/gateway/wizard"
UID = "mock-cn-acct-1"
HISTORY = [{"at": 1700000000, "request_id": "docker-fixture", "account": UID,
            "realm": "cn", "model": "fixture-model", "key": "fixture", "status": 200,
            "outcome": "completed", "total_tokens": 17, "credit": 0.125}]


def seed(accounts, usage, storage):
    import wb_ledger
    assert not any(accounts.iterdir()) and not any(usage.iterdir())
    cfg = dict(api_keys=[dict(id="fixture", name="fixture", key="fixture-local-key",
                              enabled=True, realm="cn")], usage_db_enabled=storage == "sqlite",
               scheduler_enabled=False, daily_activity=False, update_check_enabled=False,
               credits_refresh_hours=0, pricing_enabled=False)
    account = dict(uid=UID, realm="cn", product="workbuddy", domain="copilot.tencent.com",
                   nickname="Docker fixture", accessToken="fixture-only", refreshToken="fixture-only",
                   expiresAt=int(time.time()) + 86400 * 30, enabled=True, tasksEnabled=False, credits=500)
    (accounts / "settings.json").write_text(json.dumps(cfg))
    (accounts / (UID + ".json")).write_text(json.dumps(account))
    journal = usage / "usage.jsonl"
    journal.write_text("".join(json.dumps(row) + "\n" for row in HISTORY))
    if storage == "sqlite":
        wb_ledger.convert(usage, accounts=accounts)
        journal.unlink()


def check_history(usage, storage):
    db = usage / "ledger.sqlite3"
    if storage == "jsonl":
        assert not db.exists()
        records = (usage / "usage.jsonl").read_bytes().splitlines()
    else:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as cx:
            records = [raw for raw, in cx.execute("SELECT raw FROM events ORDER BY id")]
    assert [json.loads(raw) for raw in records] == HISTORY


def request(path, body=None, token=None):
    headers = {"Origin": "http://127.0.0.1:18080", "Content-Type": "application/json"}
    if token:
        headers["X-Panel-Token"] = token
    with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=5)) as conn:
        conn.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
        with conn.getresponse() as response:
            return response.status, response.read()


def login(go):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            code, body = request("/health")
            health = json.loads(body) if code == 200 else {}
            if (code == 200 and not health.get("upgrading") and
                    bool(health.get("autonomous")) == go and (not go or health.get("panel"))):
                code, body = request("/panel/login", {"password": "admin"})
                if code == 200:
                    assert Path("/proc/1/exe").samefile("/app/bin/wb-gateway") == go
                    token = json.loads(body)["token"]
                    code, status = request("/updates", token=token)
                    assert code == 200 and json.loads(status)["docker_upgrade"] is True
                    return token
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(.2)
    raise AssertionError("panel readiness timeout for " + ("Go" if go else "Python"))


def wizard(token, expected, action=None):
    code, raw = request(WIZARD, {"action": action} if action else None, token)
    assert code == 200, (action, code)
    body = json.loads(raw)
    assert body["ok"] is True
    state = body["wizard"]
    if expected is None:
        assert state is None
        return
    assert state["state"] == expected and state["reason"] == "ready", (expected, state)
    return state


def run(stage, storage):
    accounts, usage = Path("/app/accounts"), Path("/app/usage")
    if stage == "seed":
        return seed(accounts, usage, storage)
    token = login(stage == "restart")
    assert request(WIZARD)[0] == 401
    if stage in ("restart", "rollback"):
        if stage == "restart":
            wizard(token, None)
        check_history(usage, "sqlite")
        return
    check_history(usage, storage)
    if stage == "keep":
        offer = wizard(token, "offer")
        assert offer["storage"] == storage and offer["accounts"] == 1
        assert (offer["requests"], offer["total"], offer["tokens"], offer["credit"]) == (1, 1, 17, .125)
        wizard(token, "kept", "keep")
        return
    assert stage == "upgrade"
    wizard(token, "kept")
    wizard(token, "offer", "review")
    wizard(token, "running", "start")
    fresh = login(True)
    assert request(WIZARD, token=token)[0] == 401
    report = wizard(fresh, "done")
    assert report["phase"] == "done" and report["percent"] == 100
    assert report["processed"] == report["total"] == 1
    name = report["backup"]
    assert name.endswith(".zip") and Path(name).name == name
    with zipfile.ZipFile(accounts / ".wb-data-backup" / "upgrade" / name) as archive:
        assert archive.testzip() is None
        assert "accounts/settings.json" in archive.namelist()
        assert ("usage/usage.jsonl" if storage == "jsonl" else "usage/ledger.sqlite3") in archive.namelist()
    check_history(usage, "sqlite")
    wizard(fresh, None, "dismiss")


if __name__ == "__main__":
    assert os.environ.get("WB_DOCKER_FIXTURE") == "isolated-ci"
    run(*sys.argv[1:])

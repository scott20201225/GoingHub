"""Realtime credit deduction hook: switch, idempotency and shared Go/Python path."""
import os, sys, tempfile, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'backend'))
import wb_settings, wb_usage_events

class FakeAccount(object):
    def __init__(self): self.spent = []
    def consume_credit(self, amount): self.spent.append(amount)

class FakePool(object):
    def __init__(self, account): self.account = account
    def get(self, uid): return self.account

class FakeApp(object):
    pass

tmp = tempfile.mkdtemp(prefix='wb-realtime-credit-')
app = FakeApp(); app.ACCOUNTS_DIR = tmp
account = FakeAccount(); app.POOL = FakePool(account)
wb_usage_events.initialize(app)

wb_settings.set_realtime_credit_deduct(tmp, False)
row = {'credit': 12.5, 'outcome': 'completed'}
assert wb_usage_events.apply_credit_to_account(account, row) is False
assert account.spent == []
assert not row.get('credit_applied')

wb_settings.set_realtime_credit_deduct(tmp, True)
assert wb_usage_events.apply_credit_to_account(account, row) is True
assert account.spent == [12.5]
assert row['credit_applied'] is True
assert row['credit_source'] == 'upstream_response'

# idempotent: Go policy observer may see the same ledger row again
assert wb_usage_events.apply_credit_to_account(account, row) is False
assert account.spent == [12.5]

# failed/unknown outcomes and bogus values (including NaN/Inf) never touch the balance
for bad in ({'credit': 3, 'outcome': 'failed'},
            {'credit': 3, 'outcome': 'completed', 'error': True},
            {'credit': float('nan'), 'outcome': 'completed'},
            {'credit': float('inf'), 'outcome': 'completed'},
            {'credit': float('-inf'), 'outcome': 'completed'},
            {'credit': 99999, 'outcome': 'completed'}):
    assert wb_usage_events.apply_credit_to_account(account, bad) is False
assert account.spent == [12.5]

# stream chunk with both credit & usage, followed by trailing usage-only frame, must keep credit
import wb_classic_chat, inspect
chat_src = inspect.getsource(wb_classic_chat.ChatRoutes._chat_stream_response)
assert 'last_usage["credit"] = frame_credit' in chat_src

# Issue #185: Go UsageObserver must invoke self.p.apply_credit_to_account (not undefined `app`)
# and include exception detail when logging update failures.
import wb_gateway_policy, threading
obs_acc = FakeAccount()
obs_acc.uid = 'u-obs-1'
obs_acc.credits = {'remain': 100.0}
applied = []
logs = []
class _FakeConn:
    def __init__(self, rows): self._rows = rows
    def execute(self, *args): return self
    def fetchall(self): return self._rows
    def close(self): pass
class _FakeDB:
    def __init__(self, rows): self._rows = rows
    def connection(self): return _FakeConn(self._rows)
class _ObsProxy:
    def __init__(self):
        self.POOL = type('P', (), {'accounts': [obs_acc]})()
    def _after_usage_commit(self, row): pass
    def apply_credit_to_account(self, a, row): applied.append((a.uid, row.get('credit')))
    def log(self, msg): logs.append(msg)
obs = wb_gateway_policy.UsageObserver.__new__(wb_gateway_policy.UsageObserver)
obs.p = _ObsProxy()
obs.cursor = 0
obs.db = _FakeDB([(1, json.dumps({'engine': 'go', 'account': 'u-obs-1', 'credit': 2.5, 'outcome': 'completed'}))])
obs.observe()
assert applied == [('u-obs-1', 2.5)], applied
assert obs.cursor == 1

class _StopOnce:
    def __init__(self): self.calls = 0
    def wait(self, _):
        self.calls += 1
        return self.calls > 1
obs.stop = _StopOnce()
obs.tick = lambda: (_ for _ in ()).throw(RuntimeError('boom-detail'))
obs.run()
assert len(logs) == 1 and 'boom-detail' in logs[0], logs

# Issue #241: Go UsageObserver must sync hybrid_state_v1:cooldown:* snapshots
# (including started_at / model_cap_marks from limit-events.jsonl, same-second
# updates, account-level cooldowns, and removals without clobbering fresher
# Python-side cooldowns).
import sqlite3, time, wb_accounts
cd_db_path = os.path.join(tmp, 'ledger-cooldown.sqlite3')
cx_init = sqlite3.connect(cd_db_path)
cx_init.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, raw TEXT)")
cx_init.execute("CREATE TABLE extra(id INTEGER PRIMARY KEY, name TEXT, data BLOB, stamp INTEGER)")
cx_init.commit()
cx_init.close()

class _SQLiteDB:
    def __init__(self, path): self.path = path
    def connection(self): return sqlite3.connect(self.path)

cd_acc = wb_accounts.Account({'uid': 'u-cd-1', 'accessToken': 'tok', 'realm': 'cn'}, path=None)
cd_obs = wb_gateway_policy.UsageObserver.__new__(wb_gateway_policy.UsageObserver)
cd_obs.p = type('P', (), {
    'POOL': type('Pool', (), {'accounts': [cd_acc]})(),
    '_after_usage_commit': lambda self, r: None,
    'apply_credit_to_account': lambda self, a, r: None,
    'log': lambda self, m: None,
})()
cd_obs.cursor = 0
cd_obs._cooldown_state = None
cd_obs._go_synced_cooldowns = {}
cd_obs.db = _SQLiteDB(cd_db_path)

now_ts = time.time()
reset_1 = round(now_ts + 3600)
hit_1 = round(now_ts - 120)
reset_2 = round(now_ts + 7200)
hit_2 = round(now_ts - 10)
acct_cd = round(now_ts + 600)

cx = sqlite3.connect(cd_db_path)
cx.execute("INSERT INTO extra(name, data, stamp) VALUES(?, ?, ?)", (
    'limit-events.jsonl',
    (json.dumps({'account': 'u-cd-1', 'model': 'deepseek-v4.1-flash', 'realm': 'cn', 'at': hit_1, 'reset': reset_1}) + '\n').encode(),
    1000,
))
cx.execute("INSERT INTO extra(name, data, stamp) VALUES(?, ?, ?)", (
    'hybrid_state_v1:cooldown:pool',
    json.dumps({'version': 1, 'entries': [
        {'uid': 'u-cd-1', 'model': 'deepseek-v4.1-flash', 'until_ms': reset_1 * 1000},
        {'uid': 'u-cd-1', 'model': '', 'until_ms': acct_cd * 1000},
    ]}).encode(),
    1000,
))
cx.commit()
cx.close()

cd_obs.observe()
assert abs(cd_acc.model_cooldowns.get('deepseek-v4.1-flash', 0) - reset_1) < 0.01, cd_acc.model_cooldowns
assert abs(cd_acc.model_cooldowns_at.get('deepseek-v4.1-flash', 0) - hit_1) < 0.01, cd_acc.model_cooldowns_at
assert abs(cd_acc.model_cap_marks.get('deepseek-v4.1-flash', 0) - hit_1) < 0.01, cd_acc.model_cap_marks
assert abs(cd_acc.cooldown_until - acct_cd) < 0.01, cd_acc.cooldown_until
snap_dict = cd_acc.public()
pub_cds = snap_dict.get('modelCooldowns') or []
assert len(pub_cds) == 1 and pub_cds[0]['model'] == 'deepseek-v4.1-flash' and pub_cds[0]['startedAt'] == hit_1 and pub_cds[0]['cappedAt'] == hit_1, pub_cds

# Same-second update (same stamp=1000, updated data payload) must still sync
cx = sqlite3.connect(cd_db_path)
cx.execute("INSERT INTO extra(name, data, stamp) VALUES(?, ?, ?)", (
    'limit-events.jsonl',
    (json.dumps({'account': 'u-cd-1', 'model': 'deepseek-v4.1-flash', 'realm': 'cn', 'at': hit_2, 'reset': reset_2}) + '\n').encode(),
    1000,
))
cx.execute("UPDATE extra SET data=? WHERE name='hybrid_state_v1:cooldown:pool'", (
    json.dumps({'version': 1, 'entries': [
        {'uid': 'u-cd-1', 'model': 'deepseek-v4.1-flash', 'until_ms': reset_2 * 1000},
        {'uid': 'u-cd-1', 'model': '', 'until_ms': acct_cd * 1000},
    ]}).encode(),
))
cx.commit()
cx.close()
cd_obs.observe()
assert abs(cd_acc.model_cooldowns.get('deepseek-v4.1-flash', 0) - reset_2) < 0.01, cd_acc.model_cooldowns

# Removal from Go snapshot clears previously Go-synced entries without clobbering fresher Python cooldown
fresher_py = now_ts + 9999
cd_acc.arm_model_cooldown('glm-5.3', fresher_py)
cx = sqlite3.connect(cd_db_path)
cx.execute("UPDATE extra SET data=?, stamp=1001 WHERE name='hybrid_state_v1:cooldown:pool'", (
    json.dumps({'version': 1, 'entries': []}).encode(),
))
cx.commit()
cx.close()
cd_obs.observe()
assert 'deepseek-v4.1-flash' not in cd_acc.model_cooldowns, cd_acc.model_cooldowns
assert 'deepseek-v4.1-flash' not in cd_acc.model_cooldowns_at, cd_acc.model_cooldowns_at
assert 'deepseek-v4.1-flash' not in cd_acc.model_cap_marks, cd_acc.model_cap_marks
assert cd_acc.cooldown_until == 0.0, cd_acc.cooldown_until
assert abs(cd_acc.model_cooldowns.get('glm-5.3', 0) - fresher_py) < 0.01, cd_acc.model_cooldowns

# Fresher Python cooldown on the same model must NOT be cleared when Go drops an older synced value
py_override = now_ts + 15000
cx = sqlite3.connect(cd_db_path)
cx.execute("UPDATE extra SET data=?, stamp=1002 WHERE name='hybrid_state_v1:cooldown:pool'", (
    json.dumps({'version': 1, 'entries': [
        {'uid': 'u-cd-1', 'model': 'deepseek-v4.1-flash', 'until_ms': reset_1 * 1000},
    ]}).encode(),
))
cx.commit()
cx.close()
cd_obs.observe()
cd_acc.arm_model_cooldown('deepseek-v4.1-flash', py_override)
cx = sqlite3.connect(cd_db_path)
cx.execute("UPDATE extra SET data=?, stamp=1003 WHERE name='hybrid_state_v1:cooldown:pool'", (
    json.dumps({'version': 1, 'entries': []}).encode(),
))
cx.commit()
cx.close()
cd_obs.observe()
assert abs(cd_acc.model_cooldowns.get('deepseek-v4.1-flash', 0) - py_override) < 0.01, cd_acc.model_cooldowns

print('PASS realtime credit hook')

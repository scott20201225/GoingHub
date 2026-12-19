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

print('PASS realtime credit hook')

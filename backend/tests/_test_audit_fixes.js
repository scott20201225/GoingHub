// Regression tests for post-v2.8.8 frontend audit fixes (P1 & P2).
'use strict';

const assert = require('assert');
const { dashboardHtml } = require('./_dashboard_source.js');

const html = dashboardHtml();

// 1. PR #251 CSS specificity overrides #accountToolbar .tb-group{gap:4px} and .tb-group button.sec
assert.ok(html.includes('#accountsBody #accountToolbar .tb-group{gap:3px;padding:2px}'),
  'PR #251 gap:3px must match #accountToolbar specificity');
assert.ok(html.includes('html[data-ui="next"] #accountsBody .toolbar .tb-group.tb-checkin button.sec{'),
  'PR #251 .tb-checkin button padding must beat .tb-group button.sec');

// 2. todayStamp() respects stats_tz_beijing
{
  const m = html.match(/function todayStamp\(\)\{[\s\S]*?\n\}/);
  assert.ok(m, 'missing todayStamp');
  const realNow = Date.now;
  try {
    // 2026-12-23T16:30:00Z == 2026-12-24 00:30:00 UTC+8
    const fixedMs = Date.parse('2026-12-23T16:30:00Z');
    Date.now = () => fixedMs;
    const fn = new Function('window', `${m[0]}; return todayStamp();`);
    assert.strictEqual(fn({ CURRENT_SETTINGS: { stats_tz_beijing: true } }), '2026-12-24');
  } finally {
    Date.now = realNow;
  }
}

// 3. Confirmed-revoked accounts excluded from eligibleTaskAccounts / checkin / intl picker
assert.ok(/function isAccountRevokedForTasks\(a\)/.test(html), 'missing isAccountRevokedForTasks');
assert.ok(/function eligibleTaskAccounts\(realm\)[\s\S]*?!isAccountRevokedForTasks\(a\)/.test(html),
  'eligibleTaskAccounts must exclude confirmed-revoked accounts');
assert.ok(/const checkinEligible = a =>[\s\S]*?!isAccountRevokedForTasks\(a\)/.test(html),
  'updateTaskPageCheckinCards must exclude confirmed-revoked accounts');
assert.ok(/function renderIntlTaskAccounts\(\)[\s\S]*?!isAccountRevokedForTasks\(a\)/.test(html),
  'renderIntlTaskAccounts must exclude confirmed-revoked accounts');

// 4. renderGrowthAccounts and updateGrowthOption skip intl picker
assert.ok(/function renderGrowthAccounts\(accts\)[\s\S]*?GROWTH_PICKERS\.forEach\(function\(picker\)\{\s*if\(picker\.key === 'intl'\) return;/.test(html),
  'renderGrowthAccounts must skip intl picker');
assert.ok(/function updateGrowthOption\(uid\)[\s\S]*?GROWTH_PICKERS\.forEach\(function\(picker\)\{\s*if\(picker\.key === 'intl'\) return;/.test(html),
  'updateGrowthOption must skip intl picker');

// 5. openActivityHistoryFailed filters by realm & retryableFailedCheckinUids skips already checked-in / revoked
assert.ok(/const ACT_FILTER = \{[^}]*realm: ''/.test(html), 'ACT_FILTER must include realm');
assert.ok(/function openActivityHistoryFailed\(realm\)[\s\S]*?ACT_FILTER\.realm =/.test(html),
  'openActivityHistoryFailed must persist realm');
assert.ok(/function retryableFailedCheckinUids\(rows\)/.test(html), 'missing retryableFailedCheckinUids');
{
  const m = html.match(/function isAccountRevokedForTasks\(a\)\{[\s\S]*?\n\}/);
  const rm = html.match(/function retryableFailedCheckinUids\(rows\)\{[\s\S]*?\n\}/);
  assert.ok(m && rm, 'failed to extract retryableFailedCheckinUids');
  const win = {
    ACCOUNTS: [
      { uid: 'u-done', realm: 'cn' },
      { uid: 'u-revoked', realm: 'cn', refreshRevocationConfirmed: true },
      { uid: 'u-fail', realm: 'cn' },
    ],
  };
  const fn = new Function('window', 'todayStamp', 'isCheckedInTodayLocal',
    `${m[0]}; ${rm[0]}; return retryableFailedCheckinUids;`)(
    win, () => '2026-12-26', (a) => a.uid === 'u-done'
  );
  const got = fn([
    { uid: 'u-done', task: 'checkin', ok: false, ts: '2026-12-26 08:00:00' },
    { uid: 'u-revoked', task: 'checkin', ok: false, ts: '2026-12-26 08:00:00' },
    { uid: 'u-fail', task: 'checkin', ok: false, ts: '2026-12-26 08:00:00' },
    { uid: 'u-later-ok', task: 'checkin', ok: false, ts: '2026-12-26 08:00:00' },
    { uid: 'u-later-ok', task: 'checkin', ok: true, ts: '2026-12-26 08:05:00' },
  ]);
  assert.deepStrictEqual(got, ['u-fail']);
}

// 6. retryActivityModal uses ACTIVITY_RETRY_BUSY & updateActivityRetryBtn instead of stale ot
assert.ok(/let ACTIVITY_RETRY_BUSY = false;/.test(html), 'missing ACTIVITY_RETRY_BUSY');
assert.ok(/async function retryActivityModal\(btn\)[\s\S]*?ACTIVITY_RETRY_BUSY = false;[\s\S]*?updateActivityRetryBtn\(\);/.test(html),
  'retryActivityModal finally must refresh button via updateActivityRetryBtn');

// 7. sweepGrowthTasks handles r.ok === false without r.failed
assert.ok(/async function sweepGrowthTasks[\s\S]*?else if\(r && r\.ok === false\)\{\s*totalFail \+= 1;/.test(html),
  'sweepGrowthTasks must count r.ok === false even when r.failed is missing');

// 8. runAllDailyTasks cross-button lock and canonical idle labels
assert.ok(/let DAILY_BATCH_RUNNING = false;/.test(html), 'missing DAILY_BATCH_RUNNING');
assert.ok(/function btnIdleLabel\(btn, fallback\)/.test(html), 'missing btnIdleLabel');

// 9. #logGroups uses logFilterCat, Beijing timezone parsing, and monotonic lastMark ack
assert.ok(/let logFilterCat = '';/.test(html), 'missing logFilterCat');
assert.ok(/function logMatchesFilter\(item\)[\s\S]*?logFilterCat/.test(html),
  'logMatchesFilter must check logFilterCat');
assert.ok(/logFilterCat = g\.cat;/.test(html), 'logGroups filter button must set logFilterCat');
assert.ok(/entryTsMs[\s\S]*?\+08:00/.test(html), 'entryTsMs must parse wb_time with +08:00 when Beijing TZ is enabled');
assert.ok(/logErrAckMap\[g\.sig\] >= g\.lastMark/.test(html), 'logGroups ack must use monotonic lastMark');

console.log('PASS _test_audit_fixes.js');

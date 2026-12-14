// Run with node tests/hybrid/check_credit_guard_ui.js. All responses are local fixtures.
'use strict';
const assert = require('node:assert/strict');
const {dashboardScript, dashboardHtml} = require('../_dashboard_source.js');
const dom = require('../_dom_stub.js');
const defaults = {new_session:0, precheck:false, fallback:0, stale_hours:0};
const overrides = {new_session:100000000, precheck:true, fallback:26, stale_hours:8760};
const settings = {};
const writes = [];
let status = 200;
dom.installDom({fetch: async (url, opts = {}) => {
  if(opts.method === 'POST') writes.push([url, JSON.parse(opts.body)]);
  const data = url === '/settings' ? settings : {};
  return {ok:status === 200, status, json:async () => data, text:async () => JSON.stringify(data)};
}});
const ui = new Function(dashboardScript() + `
  const notices = [];
  toast = (msg, kind) => notices.push(kind);
  return {loadSettings, applyCreditGuard, editCreditGuard, saveCreditGuard, guardInput,
          notices, accountRow, accountIsHealthy, renderCreditsDetail, fmtCatalogStamp,
          accountsInView, accountMatchesFilters, ACCOUNT_FILTERS};
`)();
const input = ui.guardInput;
const btn = document.getElementById('guardSave');
const html = dashboardHtml();
function row(state, extra = {}){
  return ui.accountRow({uid:'fixture', enabled:true, realm:'intl', creditGuardState:state, ...extra});
}

(async () => {
  assert.match(html, /oninput="editCreditGuard\(\)"/);
  assert.match(html, /onclick="saveCreditGuard\(this\)"/);
  await ui.loadSettings();
  for(const scope of ['global','intl','cn']){
    for(const [field, value] of Object.entries(defaults)){
      assert.ok(html.includes('id="guard-' + scope + '-' + field + '"'));
      const el = input(scope, field);
      assert.equal(field === 'precheck' ? el.checked : el.value, field === 'precheck' ? value : String(value));
      assert.equal(el.disabled, scope !== 'global');
    }
  }
  settings.credit_guard = {global:overrides, intl:null, cn:defaults};
  await ui.loadSettings();
  assert.equal(input('intl','precheck').checked, true);
  assert.equal(input('cn','precheck').checked, false);
  assert.equal(input('cn','inherit').checked, false);
  input('global','fallback').value = '100000000';
  ui.editCreditGuard();
  assert.equal(input('intl','fallback').value, '100000000');
  assert.equal(input('cn','fallback').value, '0');
  input('intl','inherit').checked = false;
  input('cn','inherit').checked = true;
  ui.editCreditGuard();
  input('intl','fallback').value = '0';
  input('intl','precheck').checked = false;
  ui.editCreditGuard();
  await ui.loadSettings(); // An unrelated settings refresh must preserve pending edits.
  await ui.saveCreditGuard(btn);
  assert.deepEqual(writes, [['/settings', {credit_guard:{
    global:{...overrides, fallback:100000000}, intl:{...overrides, precheck:false, fallback:0}, cn:null,
  }}]]);
  for(const [field, raw] of [['new_session','-1'],['fallback','1.5'],['fallback',''],
      ['fallback','100000001'],['new_session','100000001'],['stale_hours','8761']]){
    const el = input('intl', field);
    const saved = el.value;
    el.value = raw;
    await ui.saveCreditGuard(btn);
    assert.equal(ui.notices.at(-1), 'warn');
    el.value = saved;
  }
  assert.equal(writes.length, 1);
  status = 400;
  await ui.saveCreditGuard(btn);
  assert.equal(ui.notices.at(-1), 'bad');
  assert.equal(btn.disabled, false);
  assert.equal(writes.length, 2);
  assert.match(row('normal'), />可用</);
  assert.match(row('existing_only'), /仅续聊/);
  assert.match(row('stale'), /余额失效/);
  assert.match(row('blocked'), /暂停付费/);
  assert.match(row('blocked',{reserveBlocked:true}), />保留积分</);
  assert.match(row('normal',{creditHeld:12}), /预占积分<\/span>&nbsp;12/);
  assert.doesNotMatch(row('normal',{creditHeld:0}), /预占积分/);
  assert.equal(ui.accountIsHealthy({enabled:true, creditGuardState:'stale'}), false);
  assert.equal(ui.accountIsHealthy({enabled:true, creditGuardState:'existing_only'}), true);
  window.VIEW_REALM = 'intl';
  window.ACCOUNTS = ['normal','existing_only','stale','blocked'].map(creditGuardState =>
    ({realm:'intl', enabled:true, creditGuardState}));
  ui.ACCOUNT_FILTERS.status = 'attention';
  assert.deepEqual(ui.accountsInView().filter(ui.accountMatchesFilters).map(a => a.creditGuardState),
    ['stale','blocked']);
  assert.equal(ui.accountsInView().length, 4, 'Display filters must not narrow the batch scope');
  for(const updated_at of [1700000000, undefined]){
    ui.renderCreditsDetail({updated_at, updated:1600000000}, {});
    assert.ok(dom.byId('cmUpdatedText').textContent.endsWith(ui.fmtCatalogStamp(updated_at || 1600000000)));
  }
  console.log('credit guard UI passed');
})().catch(err => {console.error(err); process.exitCode = 1;});

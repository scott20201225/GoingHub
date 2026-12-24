/* Regression tests for the three frontend XSS fixes. Run: node tests/_test_p1_frontend_xss.js */
'use strict';

const assert = require('assert');
const {dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const script = dashboardScript();
dom.installDom({
  fetch: () => Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({})}),
});

const api = new Function(script + `
  ; return {
      a2OpenRowMenu: window.a2OpenRowMenu,
      a2ClosePopovers: window.a2ClosePopovers,
      accountGroupHeaderRow, raccoonAccountRowsGrouped,
      a2AccountGroupAction, a2RaccoonGroupAction
    };`)();

const dimStart = script.indexOf('const dimDefs = {');
const dimEnd = script.indexOf("$('dimBody').addEventListener('click'", dimStart);
if (dimStart < 0 || dimEnd < 0) throw new Error('cannot slice analytics dim code');
const analyticsState = {
  range: 'today', metric: 'tokens', dim: 'model', analytics: null,
  series: null, perf: null, heat: null, openKey: null,
};
const analytics = new Function(
  'esc', 'state', '$', 'fmtCompact', 'numSpan', 'fmtPct', 'fmtCostCny',
  'renderCreditRatio', 'visibleDimColumns', 'fullNum',
  script.slice(dimStart, dimEnd) + '\nreturn {dimDefs, buildExpandRow, donutHTML, renderDim};'
)(
  window.esc,
  analyticsState,
  id => document.getElementById(id),
  v => String(v == null ? 0 : v),
  v => String(v == null ? '—' : v),
  v => (v == null ? '—' : String(v) + '%'),
  v => String(v == null ? '—' : v),
  () => '—',
  dim => analytics.dimDefs[dim].columns,
  v => String(v == null ? 0 : v)
);
api.dimDefs = analytics.dimDefs;
api.buildExpandRow = analytics.buildExpandRow;
api.donutHTML = analytics.donutHTML;
api.renderDim = analytics.renderDim;
api.state = analyticsState;

let passed = 0;
function ok(name, fn) {
  fn();
  passed += 1;
  console.log('  ok ' + name);
}

ok('window.esc is exported and escapes quotes', () => {
  assert.strictEqual(typeof window.esc, 'function');
  assert.strictEqual(window.esc('<img src=x onerror="alert(1)">'),
    '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;');
});

ok('a2OpenRowMenu escapes malicious account nicknames', () => {
  const payload = '<img src=x onerror=alert(1)>';
  window.CODEARTS_OVERVIEW = {accounts: [{
    uid: 'ca-x', nickname: payload, tasks_enabled: true, needs_relogin: false,
  }]};
  const pop = document.getElementById('a2RowMenu');
  const anchor = {previousElementSibling: null};
  const evt = {
    currentTarget: anchor,
    target: anchor,
    preventDefault() {},
    stopPropagation() {},
  };
  api.a2OpenRowMenu(evt, 'ca-x', 'codearts');
  const out = pop.innerHTML;
  assert.ok(!out.includes('<img'), out);
  assert.ok(out.includes('&lt;img src=x onerror=alert(1)&gt;'), out);
});

ok('account and raccoon group headers never embed group names in inline JS', () => {
  const evil = 'x");alert(1);//';
  const wb = api.accountGroupHeaderRow(evil, [{uid: 'u1', group: evil, enabled: true}]);
  const rc = api.raccoonAccountRowsGrouped([{uid: 'r1', group: evil, disabled: false}]);
  for (const html of [wb, rc]) {
    const header = (html.match(/<tr class="acct-group-row"[\s\S]*?<\/tr>/) || [''])[0];
    assert.ok(header.includes('data-group="' + window.esc(evil) + '"'), header);
    const handlers = [...header.matchAll(/onclick="([^"]*)"/g)].map(m => m[1]);
    assert.ok(handlers.length > 0, header);
    for (const attr of handlers) {
      assert.ok(!attr.includes('alert'), attr);
      assert.ok(!attr.includes('&quot;'), attr);
      assert.ok(/a2(Account|Raccoon)GroupAction\(this, /.test(attr), attr);
    }
  }
});

ok('group action helpers resolve the group from data-group', () => {
  assert.strictEqual(typeof api.a2AccountGroupAction, 'function');
  assert.strictEqual(typeof api.a2RaccoonGroupAction, 'function');
  assert.ok(/getAttribute\('data-group'\)/.test(String(api.a2AccountGroupAction)));
  assert.ok(/getAttribute\('data-group'\)/.test(String(api.a2RaccoonGroupAction)));
});

ok('analytics dimension cells escape model/account/key names', () => {
  const evil = '<img src=x onerror=alert(1)>';
  api.state.analytics = {
    models: [{model: evil, window: {requests: 1, total_tokens: 10, reasoning_tokens: 0,
                                  cached_tokens: 0, speed_avg: 1, cache_hit_pct: 0,
                                  credit: 1, cost_cny: 0.1}}],
    accounts: [
      {uid: evil, nickname: evil, realm: 'intl', window_models: {'m': {tokens: 10, requests: 1}},
       window: {requests: 1, total_tokens: 10, reasoning_tokens: 0, cached_tokens: 0,
                speed_avg: 1, cache_hit_pct: 0, credit: 1, cost_cny: 0.1}},
      {uid: 'u2', nickname: evil, realm: 'intl', window_models: {},
       window: {requests: 1, total_tokens: 10, reasoning_tokens: 0, cached_tokens: 0,
                speed_avg: 1, cache_hit_pct: 0, credit: 1, cost_cny: 0.1}},
    ],
    keys: [{key: 'k1', name: evil, source: evil, realm: evil,
            window: {requests: 1, total_tokens: 10, reasoning_tokens: 0, cached_tokens: 0,
                     speed_avg: 1, cache_hit_pct: 0, credit: 1, cost_cny: 0.1}}],
    summary: {},
  };
  for (const dim of ['model', 'account', 'key']) {
    api.state.dim = dim;
    const rows = api.dimDefs[dim].rows();
    assert.ok(rows.length > 0, dim);
    for (const row of rows) {
      assert.ok(!row.who.includes('<img'), dim + ': ' + row.who);
      assert.ok(row.who.includes('&lt;img'), dim + ': ' + row.who);
    }
  }
  api.state.dim = 'model';
  api.renderDim();
  const body = document.getElementById('dimBody').innerHTML;
  assert.ok(!body.includes('<img src=x'), body);
});

ok('analytics donut and expand rows escape names in text and title attrs', () => {
  const evil = '"><img src=x onerror=alert(1)>';
  const donut = api.donutHTML([{name: evil, tokens: 10, requests: 1}], ['red']);
  assert.ok(!donut.includes('<img'), donut);
  assert.ok(donut.includes('&lt;img'), donut);

  api.state.dim = 'model';
  api.state.analytics = {
    models: [{model: 'model-x', window: {requests: 1, total_tokens: 10, reasoning_tokens: 0,
      cached_tokens: 0, speed_avg: 1, cache_hit_pct: 0, credit: 1, cost_cny: 0.1}}],
    accounts: [{uid: 'u-x', nickname: evil, realm: 'intl',
      window_models: {'model-x': {tokens: 10, requests: 1}},
      window: {requests: 1, total_tokens: 10, reasoning_tokens: 0, cached_tokens: 0,
               speed_avg: 1, cache_hit_pct: 0, credit: 1, cost_cny: 0.1}}],
    keys: [],
  };
  const expand = api.buildExpandRow(encodeURIComponent('model-x'));
  assert.ok(!expand.includes('<img'), expand);
  assert.ok(expand.includes('&lt;img'), expand);
  assert.ok(!/title="[^"]*<img/.test(expand), expand);
});

console.log('\n  ' + passed + ' frontend XSS assertions passed');

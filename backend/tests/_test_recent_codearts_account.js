/* CodeArts rows in the recent-request list show the username, not a truncated UID.

   /usage's accounts_map only covers the WorkBuddy pool, so CodeArts rows used to
   fall back to uid[:8]. The account column must resolve CodeArts accounts from
   /codearts/overview, show user_name in the cell, and show the account name and
   full account ID on hover, without affecting non-CodeArts rows. Run with Node.
*/
'use strict';

const assert = require('assert');
const {dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const CA_UID = 'c1c2c3c4d5d6e7f8a9b0c1d2e3f4a5b6';
const WB_UID = 'b1b2b3c4d5d6e7f8a9b0c1d2e3f4a5b6';
const CA_USER = 'ca_test_user';
const WB_NAME = 'WB主号';
let overviewCalls = 0;

const ROWS = [
  {iso: '2026-12-26T19:00:03', model: 'deepseek-v4.1-flash-1017', realm: 'codearts',
   account: CA_UID, stream: false, outcome: 'completed', elapsed_ms: 500,
   prompt_tokens: 10, completion_tokens: 5, total_tokens: 15, credit: 0},
  {iso: '2026-12-26T19:00:02', model: 'deepseek-v4.1-flash-1017',
   account: CA_UID, stream: false, outcome: 'completed', elapsed_ms: 480,
   prompt_tokens: 10, completion_tokens: 5, total_tokens: 15, credit: 0},
  {iso: '2026-12-26T19:00:01', model: 'deepseek-v4.1-flash', realm: 'intl',
   account: WB_UID, stream: true, outcome: 'completed', elapsed_ms: 600,
   prompt_tokens: 20, completion_tokens: 8, total_tokens: 28, credit: 1},
];

const {window: domWindow} = dom.installDom({
  fetch: url => {
    const u = String(url);
    let payload;
    if (u.includes('/codearts/overview')) {
      overviewCalls += 1;
      payload = {ok: true, accounts: [
        {uid: CA_UID, user_name: CA_USER, nickname: CA_USER, note: '办公<b>主号</b>'},
      ]};
    } else if (u.includes('/usage/recent')) {
      payload = {rows: ROWS, total: ROWS.length, page: 1, total_pages: 1, accounts_map: {}};
    } else if (u.includes('/usage/perf')) {
      payload = {errors: 0, success_rate_pct: 100};
    } else {
      payload = {realm: 'codearts', requests: 3, accounts_map: {[WB_UID]: {nickname: WB_NAME}}};
    }
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  },
});
domWindow.ACCOUNTS = [];
global.ACCOUNTS = domWindow.ACCOUNTS;

const api = new Function(dashboardScript() + `
  window.updateUI = updateUI;
  window.toast = toast;
  return { refresh };
`)();

function accountCells(html) {
  const out = [];
  for (const m of html.matchAll(/<td([^>]*data-label="账号"[^>]*)>([\s\S]*?)<\/td>/g)) {
    const title = (m[1].match(/title="([^"]*)"/) || [])[1] || '';
    out.push({title, text: m[2].replace(/<[^>]*>/g, '').trim()});
  }
  return out;
}

(async () => {
  window.VIEW_REALM = 'codearts';
  await api.refresh();
  const firstHtml = dom.byId('recent').innerHTML;
  const cells = accountCells(firstHtml);
  let checks = 0;
  const check = (label, cond) => {
    checks += 1;
    assert.ok(cond, label);
  };

  check('account column has one cell per row', cells.length === ROWS.length);
  check('CodeArts rows show user_name in the cell',
        cells[0].text === CA_USER && cells[1].text === CA_USER);
  check('CodeArts cell matches by uid even when row lacks realm',
        cells[1].text === CA_USER);
  check('CodeArts tooltip shows account name and full account ID',
        cells[0].title.includes('账号名称：' + CA_USER) && cells[0].title.includes('账号ID：' + CA_UID));
  check('CodeArts note is HTML-escaped inside tooltip',
        cells[0].title.includes('备注：办公&lt;b&gt;主号&lt;/b&gt;') && !cells[0].title.includes('<b>'));
  check('non-CodeArts row keeps nickname and original UID tooltip',
        cells[2].text === WB_NAME && cells[2].title === WB_UID);
  check('CodeArts overview fetched once to build the map', overviewCalls === 1);

  await api.refresh();
  await api.refresh();
  check('subsequent polls reuse cached CodeArts overview without refetch',
        overviewCalls === 1);
  check('subsequent identical renders keep account cells unchanged',
        accountCells(dom.byId('recent').innerHTML)[0].title === cells[0].title);

  console.log('recent CodeArts account assertions passed (' + checks + ' checks)');
})().catch(err => { console.error(err); process.exit(1); });

/* 单账号保留积分覆盖（reserveCreditsOverride）：看板列 + 输入框 + /accounts/set。
 *
 * Run with Node: node tests/_test_account_reserve_override_ui.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 1. 结构：表头 / colgroup / 样式 / 函数接线 / 三语词典 -------------- */

assert.ok(/col\.acct-col-reserve\{width:60px\}/.test(html),
  '桌面 colgroup 应为保留积分列设定基础宽度');
assert.ok(/@media \(min-width:1280px\)[\s\S]*?col\.acct-col-reserve\{width:5\.5%\}/.test(html),
  '保留积分列应参与宽屏比例分配');
assert.ok(/@media \(max-width:640px\)[\s\S]*?table\.account-cards td:nth-child\(12\)::before\{content:'保留积分'/.test(html),
  '窄屏卡片应给第 12 列保留积分加上前缀标签');
assert.ok(/<th style="text-align:center" title="[^"]*">保留积分<\/th>/.test(html),
  '账号表应有「保留积分」表头');
assert.ok(/const RESERVE_OVERRIDE_TIP = /.test(script), '应定义 RESERVE_OVERRIDE_TIP');
assert.ok(/onchange="setAccountReserveCredits/.test(script),
  '保留积分输入框应绑定 setAccountReserveCredits');
assert.ok(/async function setAccountReserveCredits\(uid, rawValue, inputEl\)/.test(script),
  '应定义 setAccountReserveCredits(uid, rawValue, inputEl)');

assert.ok(/'留空继承': 'Inherit'/.test(script), 'EN 词典应有「留空继承」条目');
assert.ok(/'保留积分已恢复继承全局设置': 'Reserved credits reset to inherit global setting'/.test(script),
  'EN 词典应有恢复继承提示');
assert.ok(/"保留积分已设为 0：允许用到 0": "保留積分已設為 0：允許用到 0"/.test(script),
  'Hant 词典应有设为 0 提示');

/* ---- 2. 行为：accountRow 渲染与 setAccountReserveCredits 请求体 ---------- */

const REQUESTS = [];
dom.installDom({
  fetch: (url, opts) => {
    REQUESTS.push({url: String(url), opts: opts || {}});
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({}),
      text: () => Promise.resolve('{}'),
    });
  },
});

const realLog = console.log;
console.log = () => {};
let api;
try {
  api = new Function(script + `
    return {
      accountRow: accountRow,
      setAccountReserveCredits: setAccountReserveCredits,
    };`)();
} finally {
  console.log = realLog;
}

function rowHtml(extra){
  return api.accountRow(Object.assign({
    uid: 'uid-ro-1', nickname: 'n', realm: 'intl', enabled: true,
    source: 'oauth', product: 'workbuddy', weight: 1, reserveCredits: 20,
    reserveCreditsOverride: null,
  }, extra || {}));
}

const inheritHtml = rowHtml({reserveCredits: 20, reserveCreditsOverride: null});
assert.ok(inheritHtml.includes('data-label="保留积分"'), '应渲染保留积分单元格');
assert.ok(inheritHtml.includes('value="" placeholder="20"'),
  '未覆盖时应留空并用继承值作为 placeholder: ' + inheritHtml);

const zeroHtml = rowHtml({reserveCredits: 0, reserveCreditsOverride: 0});
assert.ok(zeroHtml.includes('value="0" placeholder=""'),
  '设为 0 时应渲染 value="0": ' + zeroHtml);

const customHtml = rowHtml({reserveCredits: 35, reserveCreditsOverride: 35});
assert.ok(customHtml.includes('value="35" placeholder=""'),
  '设为正整数时应渲染对应数值: ' + customHtml);

async function runRequests(){
  REQUESTS.length = 0;
  await api.setAccountReserveCredits('uid-ro-1', '0', null);
  assert.strictEqual(REQUESTS[0].url, '/accounts/set');
  assert.deepStrictEqual(JSON.parse(REQUESTS[0].opts.body),
    {uid: 'uid-ro-1', reserveCreditsOverride: 0});

  REQUESTS.length = 0;
  await api.setAccountReserveCredits('uid-ro-1', '20', null);
  assert.deepStrictEqual(JSON.parse(REQUESTS[0].opts.body),
    {uid: 'uid-ro-1', reserveCreditsOverride: 20});

  REQUESTS.length = 0;
  await api.setAccountReserveCredits('uid-ro-1', '', null);
  assert.deepStrictEqual(JSON.parse(REQUESTS[0].opts.body),
    {uid: 'uid-ro-1', reserveCreditsOverride: null});

  REQUESTS.length = 0;
  await api.setAccountReserveCredits('uid-ro-1', '-5', null);
  assert.strictEqual(REQUESTS.length, 0, '负数不应发请求');
}

runRequests().then(() => {
  console.log('_test_account_reserve_override_ui.js: all assertions passed');
}).catch(err => {
  console.error(err);
  process.exit(1);
});

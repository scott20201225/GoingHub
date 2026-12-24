/* 账号区取消折叠：标题为纯文本、正文始终展开，兼容旧版 settings.json 残留值。
 *
 * Run with Node: node tests/_test_accounts_collapse.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 1. 结构：标题为纯文本 span，不是可折叠 button ---------------- */

assert.ok(html.includes('<span id="accountsToggle">账号列表</span>'),
  '账号列表标题应为纯文本 span，不再是可折叠按钮');
assert.ok(!/<button[^>]*id="accountsToggle"/.test(html),
  '#accountsToggle 不应再是 button');
assert.ok(!html.includes('onclick="toggleAccountsSection('),
  '页面中不应再绑定 toggleAccountsSection 点击事件');

assert.ok(html.includes('<span id="raccoonAccountsToggle">小浣熊账号</span>'),
  '小浣熊账号标题应为纯文本 span，不再是可折叠按钮');
assert.ok(!/<button[^>]*id="raccoonAccountsToggle"/.test(html),
  '#raccoonAccountsToggle 不应再是 button');

assert.ok(/<div id="accountsBody" class="collapse">/.test(html),
  '正文容器 #accountsBody 保留');
const countAt = html.indexOf('id="acctCount"');
const bodyAt = html.indexOf('id="accountsBody"');
assert.ok(countAt > 0 && bodyAt > 0 && countAt < bodyAt,
  '账号计数应保留在标题行');

/* ---- 2. 行为：即便旧 settings.json 含 accounts_collapsed: true，也始终保持展开 ---- */

let SETTINGS = {};
const calls = [];

dom.installDom();
global.fetch = (url, options) => {
  calls.push({url: url, body: options && options.body});
  const payload = url === '/settings' ? SETTINGS : {accounts: [], slots: [], results: []};
  return Promise.resolve({
    status: 200, ok: true,
    json: () => Promise.resolve(payload),
    text: () => Promise.resolve(JSON.stringify(payload)),
  });
};

const realLog = console.log;
console.log = () => {};
let api;
try {
  api = new Function(script + `
    return {
      loadSettings: loadSettings,
      toggleAccountsSection: toggleAccountsSection,
      accountsCollapsed: accountsCollapsed,
      loadAccounts: loadAccounts,
      openPulseAccounts: openPulseAccounts,
    };`)();
} catch(e) {
  console.log = realLog;
  console.error('脚本求值失败:', e.message);
  process.exit(1);
}

const element = id => document.getElementById(id);
const collapsedClass = () => element('accountsBody').classList.contains('collapsed');

function check(label, ok, detail) {
  assert.ok(ok, label + (detail === undefined ? '' : '  -> ' + detail));
}

(async () => {
  // 2a. 缺省保持展开。
  SETTINGS = {version: 'v2.8.6'};
  await api.loadSettings(true);
  check('缺省应是展开', api.accountsCollapsed() === false);
  check('缺省时正文不带 collapsed', collapsedClass() === false);

  // 2b. 旧 settings.json 残留 true：仍然强制展开。
  SETTINGS = {accounts_collapsed: true};
  await api.loadSettings(true);
  check('残留 true 也应保持展开', api.accountsCollapsed() === false);
  check('残留 true 时正文不带 collapsed', collapsedClass() === false);

  // 2c. 显式调用 toggleAccountsSection 也不折叠、不写设置。
  calls.length = 0;
  await api.toggleAccountsSection();
  check('toggleAccountsSection 不应折叠正文', api.accountsCollapsed() === false && !collapsedClass());
  check('toggleAccountsSection 不应保存 accounts_collapsed',
    calls.filter(c => c.url === '/settings/save').length === 0);

  // 2d. openPulseAccounts 仍能定位到 #accountsToggle。
  window.__NEXT_UI__ = false;
  let focused = false;
  element('accountsToggle').focus = () => { focused = true; };
  element('accountsToggle').scrollIntoView = () => {};
  api.openPulseAccounts();
  check('openPulseAccounts 仍应聚焦 #accountsToggle', focused === true);

  console.log = realLog;
  console.log('账号区取消折叠断言通过（结构 7 项 + 行为 7 项）');
})().catch(e => {
  console.log = realLog;
  console.error(e && e.stack || e);
  process.exit(1);
});

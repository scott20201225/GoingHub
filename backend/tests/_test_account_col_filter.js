/* WPS/Excel 风格表头多选筛选（WorkBuddy / CodeArts / 小浣熊账号表）。
 *
 * Run with Node: node tests/_test_account_col_filter.js
 */
'use strict';

const assert = require('assert');
const vm = require('vm');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();

let passed = 0;
function ok(name, fn) {
  fn();
  passed += 1;
  console.log('  ok ' + name);
}

// ── 1. 静态契约 ───────────────────────────────────────────────

ok('CSS 样式与无文本节点漏斗按钮契约', () => {
  assert.ok(html.includes('th.has-col-filter{position:relative;padding-right:24px}'));
  assert.ok(html.includes('th.has-col-filter.sortable .sort-arrow{right:21px}'));
  assert.ok(html.includes('.col-filter-btn.is-active[data-count]::after{'));
  assert.ok(html.includes('.col-filter-pop{'));
  assert.ok(html.includes('.col-filter-bar{'));
  assert.ok(!/<svg[^>]*>[^<]*[A-Za-z\u4e00-\u9fa5]/.test(
    html.match(/const COL_FILTER_SVG = '([^']+)';/)[1]
  ), 'funnel SVG must not contain text nodes');
});

ok('三张账号表均已接入表头筛选与清除逻辑', () => {
  assert.ok(script.includes("if(!skipColFilters && typeof accountMatchesColFilters === 'function' && !accountMatchesColFilters('accounts', a)) return false;"));
  assert.ok(script.includes("if(!skipColFilters && typeof accountMatchesColFilters === 'function' && !accountMatchesColFilters('codeartsAccountsTable', a)) return false;"));
  assert.ok(script.includes("if(!skipColFilters && typeof accountMatchesColFilters === 'function' && !accountMatchesColFilters('raccoonAccountsTable', a)) return false;"));
  assert.ok(script.includes("TABLE_COL_FILTERS.accounts = {};"));
  assert.ok(script.includes("TABLE_COL_FILTERS.codeartsAccountsTable = {};"));
  assert.ok(script.includes("TABLE_COL_FILTERS.raccoonAccountsTable = {};"));
  assert.ok(script.includes("decorateTableColFilters('accounts')"));
  assert.ok(script.includes("decorateTableColFilters(\"codeartsAccountsTable\")"));
  assert.ok(script.includes("decorateTableColFilters(\"raccoonAccountsTable\")"));
  assert.ok(script.includes("colFilterSignature('accounts')"));
});

ok('sortHeaderAt 屏蔽漏斗按钮和筛选浮层的点击', () => {
  const fn = script.slice(script.indexOf('function sortHeaderAt(e)'),
                          script.indexOf('document.addEventListener(\'click\', e =>'));
  assert.ok(fn.includes("e.target.closest('.col-filter-btn, .col-filter-pop')"));
});

// ── 2. 行为测试（最小 DOM 替身） ───────────────────────────────

function makeEl(tag) {
  const attrs = new Map();
  const classes = new Set();
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    hidden: false,
    innerHTML: '',
    textContent: '',
    value: '',
    style: {},
    children: [],
    parentNode: null,
    get className() { return Array.from(classes).join(' '); },
    set className(v) {
      classes.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      contains: c => classes.has(c),
      toggle: (c, force) => {
        const on = force === undefined ? !classes.has(c) : !!force;
        if (on) classes.add(c); else classes.delete(c);
        return on;
      },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) { attrs.delete(k); },
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      if (child.id) byId.set(child.id, child);
      return child;
    },
    insertBefore(child, ref) {
      child.parentNode = this;
      const idx = this.children.indexOf(ref);
      if (idx >= 0) this.children.splice(idx, 0, child);
      else this.children.push(child);
      if (child.id) byId.set(child.id, child);
      return child;
    },
    querySelector(sel) {
      if (sel === '.col-filter-btn') return this.children.find(c => c.classList.contains('col-filter-btn')) || null;
      if (sel === 'table') return this.children.find(c => c.tagName === 'TABLE') || null;
      if (sel === '.col-filter-search') return null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === 'thead th') return this._ths || [];
      return [];
    },
    getBoundingClientRect() { return {left: 100, right: 180, top: 60, bottom: 84}; },
    closest(sel) {
      if (sel === '.col-filter-btn, .col-filter-pop' && (this.classList.contains('col-filter-btn') || this.classList.contains('col-filter-pop'))) return this;
      if (sel === 'th' && this.tagName === 'TH') return this;
      if (sel === 'table' && this.tagName === 'TABLE') return this;
      return this.parentNode ? this.parentNode.closest(sel) : null;
    },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    },
  };
  return el;
}

const byId = new Map();
const bodyEl = makeEl('body');
const listeners = {};

const wbHostParent = makeEl('div');
const wbHost = makeEl('div');
wbHost.id = 'accounts';
wbHostParent.appendChild(wbHost);

const wbTable = makeEl('table');
wbTable.setAttribute('data-sort-id', 'accounts');
const wbThs = Array.from({length: 17}, (_, i) => {
  const th = makeEl('th');
  th.textContent = 'Col' + i;
  th.parentNode = makeEl('tr');
  th.parentNode.children = [];
  return th;
});
wbTable._ths = wbThs;
wbHost.appendChild(wbTable);

const wbAccounts = [
  {uid: 'u1', realm: 'cn', enabled: true, tier: {package: 'Pro'}, group: '主力', poolScope: 'text', product: 'workbuddy', tasksEnabled: true, proxySlot: 's1'},
  {uid: 'u2', realm: 'cn', enabled: true, tier: {package: 'Free'}, group: '主力', poolScope: 'media', product: 'cli', warmingUp: true, tasksEnabled: false, inCooldown: true},
  {uid: 'u3', realm: 'cn', enabled: false, tier: {package: 'Pro'}, group: '', poolScope: 'text', product: 'vscode', disabledModels: ['m1'], tasksEnabled: true, accountBanned: true},
  {uid: 'u4', realm: 'cn', enabled: true, tier: {package: 'Free'}, group: '备用', poolScope: 'text', product: 'workbuddy', tasksEnabled: true, refreshRevocationConfirmed: true, proxy: 'http://1.2.3.4:8080'},
];

const caAccounts = [
  {uid: 'c1', disabled: false, proxy_slot: 's1', checkin: {ok: true}},
  {uid: 'c2', disabled: false, cooling: true, checkin: {ok: false, message: 'err'}},
  {uid: 'c3', disabled: true, credits: {remain: 0}},
];

const rcAccounts = [
  {uid: 'r1', disabled: false, group: 'G1', note: 'hi', checkin: {ok: true}, proxy_slot: 's1'},
  {uid: 'r2', disabled: false, model_cooldowns: {m1: 120}, device_bound: 'unbound', checkin: {status: 'claimable', message: 'claim'}},
  {uid: 'r3', disabled: true, disabled_models: ['x1']},
];

const startIdx = script.indexOf('function sortHeaderAt(e)');
const endIdx = script.indexOf('function setCostCurrency(');
assert.ok(startIdx > 0 && endIdx > startIdx, 'cannot slice col filter block');
const slice = script.slice(startIdx, endIdx);

const ctx = {
  console,
  Set, Map, Object, Array, String, Number, Boolean, Math, JSON, Date,
  setTimeout: () => 0,
  window: {
    innerWidth: 1280,
    innerHeight: 720,
    CODEARTS_OVERVIEW: {accounts: caAccounts},
    RACCOON_OVERVIEW: {accounts: rcAccounts},
  },
  document: {
    body: bodyEl,
    getElementById: id => byId.get(id) || null,
    createElement: tag => makeEl(tag),
    addEventListener: (ev, fn) => {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
  },
  PROXY_SLOTS: [{id: 's1', label: '香港家宽'}],
  POOL_FILTER: 'all',
  ACCT_PAGE: 1,
  RACCOON_PAGE: 1,
  esc: s => String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  hasConfirmedRevocation: a => !!(a && !a.apiKey && a.refreshRevocationConfirmed === true),
  isAcctCredentialed: a => !!(a && !a.accountBanned && !a.refreshRevocationConfirmed),
  activityStatusOf: a => ({isCn: true, gas: {kind: a.uid === 'u1' ? 'ok' : 'none'}, streak: {kind: a.uid === 'u1' ? 'done' : 'none'}}),
  accountsInView: () => wbAccounts,
  accountMatchesFilters: (a, skipCol) => skipCol ? true : ctx.accountMatchesColFilters('accounts', a),
  codeartsFilteredAccounts: (r, skipCol) => ((r && r.accounts) || []).filter(a => skipCol ? true : ctx.accountMatchesColFilters('codeartsAccountsTable', a)),
  raccoonAccountMatchesFilters: (a, skipCol) => skipCol ? true : ctx.accountMatchesColFilters('raccoonAccountsTable', a),
  toggleTableSort: () => {},
  clearAccountSelection: () => {},
  clearCodeartsSelection: () => {},
  clearRaccoonSelection: () => {},
  renderAccounts: () => { ctx.decorateTableColFilters('accounts'); },
  renderCodeartsAccounts: () => {},
  renderRaccoonAccounts: () => {},
};
vm.createContext(ctx);
vm.runInContext(slice + '\nthis.TABLE_COL_FILTERS = TABLE_COL_FILTERS;', ctx);

ok('WorkBuddy 状态多选（OR）与跨列组合（AND）', () => {
  ctx.TABLE_COL_FILTERS.accounts = {status: new Set(['正常', '冷却中'])};
  const hit2 = wbAccounts.filter(a => ctx.accountMatchesColFilters('accounts', a)).map(a => a.uid);
  assert.deepStrictEqual(hit2, ['u1', 'u2']);

  ctx.TABLE_COL_FILTERS.accounts = {status: new Set(['正常', '冷却中']), tier: new Set(['Pro'])};
  const hitAnd = wbAccounts.filter(a => ctx.accountMatchesColFilters('accounts', a)).map(a => a.uid);
  assert.deepStrictEqual(hitAnd, ['u1']);

  ctx.TABLE_COL_FILTERS.accounts = {tags: new Set(['预热后置', '有禁用模型'])};
  const hitTags = wbAccounts.filter(a => ctx.accountMatchesColFilters('accounts', a)).map(a => a.uid);
  assert.deepStrictEqual(hitTags, ['u2', 'u3']);
});

ok('跨列选项统计（WPS/Excel 口径）排除本列但受其他列影响', () => {
  ctx.TABLE_COL_FILTERS.accounts = {tier: new Set(['Pro'])};
  const statusOpts = ctx.colFilterOptionsFor('accounts', 'status');
  const map = new Map(statusOpts.map(o => [o.value, o.count]));
  assert.strictEqual(map.get('正常'), 1);
  assert.strictEqual(map.get('账号封禁'), 1);
  assert.strictEqual(map.has('冷却中'), false);

  // 已选值即使当前计数为 0 也必须保留以便取消勾选
  ctx.TABLE_COL_FILTERS.accounts = {tier: new Set(['Pro']), status: new Set(['冷却中'])};
  const statusOptsWithZero = ctx.colFilterOptionsFor('accounts', 'status');
  const coolOpt = statusOptsWithZero.find(o => o.value === '冷却中');
  assert.ok(coolOpt && coolOpt.count === 0 && coolOpt.checked === true);
});

ok('decorateTableColFilters 不污染 th.textContent 且正确更新漏斗状态与筛选条', () => {
  ctx.TABLE_COL_FILTERS.accounts = {status: new Set(['正常', '冷却中'])};
  ctx.decorateTableColFilters('accounts');
  const statusTh = wbThs[5];
  assert.strictEqual(statusTh.textContent, 'Col5', 'button must not alter th.textContent');
  assert.ok(statusTh.classList.contains('has-col-filter'));
  const btn = statusTh.querySelector('.col-filter-btn');
  assert.ok(btn && btn.classList.contains('is-active'));
  assert.strictEqual(btn.getAttribute('data-count'), '2');

  const bar = byId.get('colFilterBar_accounts');
  assert.ok(bar && !bar.hidden && bar.innerHTML.includes('状态: 正常、冷却中'));

  // 点击漏斗按钮不触发排序
  assert.strictEqual(ctx.sortHeaderAt({target: btn}), null);
  // 点击 sortable 表头自身仍触发排序
  statusTh.classList.add('sortable');
  statusTh.parentNode = makeEl('tr');
  statusTh.parentNode.children = wbThs;
  statusTh.parentNode.parentNode = wbTable;
  const hit = ctx.sortHeaderAt({target: statusTh});
  assert.ok(hit && hit.id === 'accounts' && hit.col === 5);
});

ok('CodeArts 与小浣熊表头多选筛选', () => {
  ctx.TABLE_COL_FILTERS.codeartsAccountsTable = {status: new Set(['冷却中', '已停用'])};
  assert.deepStrictEqual(caAccounts.filter(a => ctx.accountMatchesColFilters('codeartsAccountsTable', a)).map(a => a.uid), ['c2', 'c3']);

  ctx.TABLE_COL_FILTERS.codeartsAccountsTable = {checkin: new Set(['已签到']), egress: new Set(['香港家宽'])};
  assert.deepStrictEqual(caAccounts.filter(a => ctx.accountMatchesColFilters('codeartsAccountsTable', a)).map(a => a.uid), ['c1']);

  ctx.TABLE_COL_FILTERS.raccoonAccountsTable = {status: new Set(['模型冷却', '未绑定设备'])};
  assert.deepStrictEqual(rcAccounts.filter(a => ctx.accountMatchesColFilters('raccoonAccountsTable', a)).map(a => a.uid), ['r2']);

  ctx.TABLE_COL_FILTERS.raccoonAccountsTable = {tags: new Set(['分组: G1'])};
  assert.deepStrictEqual(rcAccounts.filter(a => ctx.accountMatchesColFilters('raccoonAccountsTable', a)).map(a => a.uid), ['r1']);
});

ok('clearTableColFilters 清空状态并隐藏筛选条', () => {
  ctx.TABLE_COL_FILTERS.accounts = {status: new Set(['正常']), tier: new Set(['Pro'])};
  ctx.clearTableColFilters('accounts', 'tier');
  assert.deepStrictEqual(ctx.activeColFilterKeys('accounts'), ['status']);
  ctx.clearTableColFilters('accounts');
  assert.deepStrictEqual(ctx.activeColFilterKeys('accounts'), []);
  const bar = byId.get('colFilterBar_accounts');
  assert.ok(bar && bar.hidden === true);
});

ok('浮层打开 / 仅选 / 搜索过滤渲染正常', () => {
  const btn = wbThs[5].querySelector('.col-filter-btn');
  ctx.openColFilterPopover('accounts', 'status', btn);
  const pop = byId.get('wbColFilterPop');
  assert.ok(pop && !pop.hidden && pop.innerHTML.includes('筛选：状态'));
  assert.ok(pop.innerHTML.includes('data-only="冷却中"'));
  ctx.applyColFilterSet('accounts', 'status', new Set(['冷却中']));
  assert.deepStrictEqual(Array.from(ctx.TABLE_COL_FILTERS.accounts.status), ['冷却中']);
  ctx.closeColFilterPopover();
  assert.ok(pop.hidden === true);
});

console.log('\n  ' + passed + ' checks passed (account column filters)');

/* 一键刷新积分：每个账号单独请求，先回来的先更新页面，不等整批。
 *
 * 钉住：第一个响应 resolve 后立即 renderAccounts + 合并该 uid，
 * 第二个响应还没回来时不算完成；全部完成后再统一 loadAccounts/refresh。
 */
'use strict';
const assert = require('assert');

const html = require('./_dashboard_source.js').dashboardHtml();
const start = html.indexOf('async function fetchCredits(btn){');
assert.ok(start > 0, '找不到 fetchCredits');
let depth = 0, end = -1;
for(let i = start; i < html.length; i++){
  if(html[i] === '{') depth++;
  else if(html[i] === '}'){ depth--; if(depth === 0){ end = i + 1; break; } }
}
assert.ok(end > start, 'fetchCredits 括号未闭合');
const src = html.slice(start, end);

const pending = [];
let renders = 0, loads = 0, refreshes = 0;
const toasts = [];
const win = {ACCOUNTS: [{uid: 'a', credits: null}, {uid: 'b', credits: null}]};
const postJSON = function(url, payload){
  return new Promise(resolve => pending.push({url: url, payload: payload, resolve: resolve}));
};
const scope = {uids: ['a', 'b'], selected: false};
const renderAccounts = function(){ renders++; };
const loadAccounts = async function(){ loads++; };
const refresh = async function(){ refreshes++; };
const toast = function(msg, kind){ toasts.push([msg, kind]); };
const fakeConsole = {log(){}};

const fetchCredits = new Function(
  'window', 'postJSON', 'acctScopeUids', 'renderAccounts',
  'loadAccounts', 'refresh', 'toast', 'console',
  src + '\nreturn fetchCredits;'
)(win, postJSON, () => scope, renderAccounts, loadAccounts, refresh, toast, fakeConsole);

(async () => {
  const p = fetchCredits(null);
  await new Promise(r => setImmediate(r));
  assert.strictEqual(pending.length, 2, '每个账号应单独请求');
  assert.deepStrictEqual(pending[0].payload, {uid: 'a'});
  assert.deepStrictEqual(pending[1].payload, {uid: 'b'});

  // 第一个账号回来：立刻更新页面，不等第二个。
  pending[0].resolve({accounts: [
    {uid: 'a', credits: {remain: 10}},
    {uid: 'b', credits: null},
  ]});
  await new Promise(r => setImmediate(r));
  assert.ok(renders >= 1, '第一个响应后应重绘');
  assert.strictEqual(win.ACCOUNTS[0].credits.remain, 10, '先到的 uid 应先更新');
  assert.strictEqual(win.ACCOUNTS[1].credits, null, '未完成的 uid 不应被旧快照覆盖');
  assert.strictEqual(loads, 0, '整批未完成时不应整表回读');

  pending[1].resolve({accounts: [
    {uid: 'a', credits: null},
    {uid: 'b', credits: {remain: 20}},
  ]});
  await p;
  assert.strictEqual(win.ACCOUNTS[1].credits.remain, 20, '第二个 uid 也更新');
  assert.strictEqual(win.ACCOUNTS[0].credits.remain, 10, '并发下先完成的不能被旧快照回退');
  assert.strictEqual(loads, 1, '最后统一回读一次');
  assert.strictEqual(refreshes, 1);
  assert.ok(toasts.length >= 1 && toasts[0][0].includes('已刷新'), '最终 toast');

  // 验证 patchAccountRowInDom 仅原地更新目标行的显示单元格，不替换其它行节点。
  const pStart = html.indexOf('const ACCOUNT_PATCH_LABELS =');
  const pEnd = html.indexOf('\nasync function fetchCredits(', pStart);
  assert.ok(pStart > 0 && pEnd > pStart, '找不到 patchAccountRowInDom');
  const mkCell = (label, txt, attrs) => ({
    innerHTML: txt,
    attrs: Object.assign({ 'data-label': label }, attrs || {}),
    getAttribute(k){ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    setAttribute(k, v){ this.attrs[k] = String(v); },
    removeAttribute(k){ delete this.attrs[k]; },
  });
  const trA = {
    attrs: { 'data-uid': 'a' },
    getAttribute(k){ return this.attrs[k] || null; },
    children: [mkCell('积分', 'old-a', { 'data-sort': '1' }), mkCell('操作', 'btn-a')],
  };
  const trB = {
    attrs: { 'data-uid': 'b' },
    getAttribute(k){ return this.attrs[k] || null; },
    children: [mkCell('积分', 'old-b'), mkCell('操作', 'btn-b')],
  };
  const tbody = { children: [trA, trB] };
  const fakeDoc = {
    getElementById: id => id === 'accounts' ? { querySelector: () => tbody } : null,
    createElement: () => ({
      innerHTML: '',
      querySelector: () => ({
        children: [
          mkCell('积分', 'new-a', { 'data-sort': '99', 'data-tip': 'updated' }),
          mkCell('操作', 'SHOULD_NOT_OVERWRITE'),
        ],
      }),
    }),
  };
  let syncedFp = null;
  const patchFn = new Function(
    'document', 'accountRow', 'accountsRenderFp',
    html.slice(pStart, pEnd) + '\nlet lastAccountsFp = ""; return { patchAccountRowInDom, getFp: () => lastAccountsFp };'
  )(fakeDoc, () => '', () => 'fp-1');
  assert.strictEqual(patchFn.patchAccountRowInDom({ uid: 'a' }), true);
  assert.strictEqual(trA.children[0].innerHTML, 'new-a', '目标行积分格应原地更新');
  assert.strictEqual(trA.children[0].getAttribute('data-sort'), '99');
  assert.strictEqual(trA.children[0].getAttribute('data-tip'), 'updated');
  assert.strictEqual(trA.children[1].innerHTML, 'btn-a', '操作列 DOM 不应被替换');
  assert.strictEqual(trB.children[0].innerHTML, 'old-b', '其他行不应被触碰');
  assert.strictEqual(patchFn.getFp(), 'fp-1', '应同步 lastAccountsFp');
  assert.strictEqual(patchFn.patchAccountRowInDom({ uid: 'missing' }), true, '不在当前页也返回 true 不触发整表重绘');
  assert.ok(html.includes('data-uid="\' + uidAttr + \'"'), 'accountRow 应输出 data-uid 属性');

  console.log('fetch credits async assertions passed');
})().catch(e => { console.error(e); process.exit(1); });

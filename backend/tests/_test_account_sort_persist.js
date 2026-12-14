/* 账号表排序：自动刷新必须以用户持久化的选择为准。
 * 钉住渲染和轮询共用的持久化同步逻辑：
 * 内存态即使被别的渲染路径改成“活动逆序(5:desc)”，也要恢复成用户点过的
 * “状态正序(4:asc)”。
 */
'use strict';
const assert = require('assert');
const html = require('./_dashboard_source.js').dashboardHtml();

const start = html.indexOf('function syncAccountSort(id){');
const end = html.indexOf('\n}', start);
assert.ok(start > 0 && end > start, '账号表排序持久化防护块不存在');
const src = html.slice(start, end + 2);

const localStorage = {
  getItem(k){ return k === 'wb-sort-accounts' ? '4:asc' : null; },
};
const SORT_STATE = {accounts: {col: 5, dir: 'desc'}};
const SORT_KEY_PREFIX = 'wb-sort-';
const sync = new Function('localStorage', 'SORT_STATE', 'SORT_KEY_PREFIX',
  src + '\nreturn syncAccountSort;')(localStorage, SORT_STATE, SORT_KEY_PREFIX);
assert.strictEqual(sync('accounts'), true);
assert.strictEqual(sync('accounts'), false, '排序没有变化时不重复触发重绘');

assert.deepStrictEqual(SORT_STATE.accounts, {col: 4, dir: 'asc'},
  '应从 localStorage 恢复用户选择的状态正序');
assert.ok(src.includes("localStorage.getItem(SORT_KEY_PREFIX + id)"));
console.log('account sort persist assertions passed');

/* 剩余积分的两个显示维度：总剩余（全部账号）与可用（不含凭证失效/禁用/护栏的）。
 *
 * 区域卡片总积分含全部账号；「可用积分」与临期副行用 isAcctCreditUsable（排除死号/
 * 封禁/吊销/护栏/余额保护，短暂冷却账号的积分金额与临期包不扣出），底部 N/M 的 N 用
 * isAcctUsable 与右侧「账号概况·可用」一致。这里钉住 updateUI 的分维度求和逻辑。
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 结构：两张区域卡片都有可用积分的挂点 --------------------------- */

assert.ok(html.includes('id="tabIntlAvailCred"'), '国际版卡片应有 tabIntlAvailCred');
assert.ok(html.includes('id="tabCnAvailCred"'), '国内版卡片应有 tabCnAvailCred');
assert.ok(html.includes('id="tabIntlCredits"'), '国际版卡片应保留总剩余挂点');
assert.ok(html.includes('id="tabIntlAcctsDetail"'), '国际版卡片应有账号明细拆分挂点');
assert.ok(html.includes('id="tabCnAcctsDetail"'), '国内版卡片应有账号明细拆分挂点');
assert.ok(!/0\/0 可用/.test(html), '旧文案「0/0 可用」应已改为「0/0 账号」');

/* ---- 行为：updateUI 按维度求和 ------------------------------------- */

dom.installDom({fetch: () => Promise.resolve({ok: true, status: 200,
  json: () => Promise.resolve({}), text: () => Promise.resolve('')})});

const realLog = console.log;
console.log = () => {};
let api;
try {
  api = new Function(script + `
    return { updateUI: updateUI };`)();
} catch(e) {
  console.log = realLog;
  console.error('脚本求值失败:', e.message);
  process.exit(1);
}
console.log = realLog;

const el = id => document.getElementById(id);

window.ACCOUNTS = [
  // 国际版：正常 100 + 停用 50 + 日限额 25 + 积分限额 5 → 总 180 / 可用 100
  {uid: 'i1', realm: 'intl', enabled: true,  credits: {remain: 100}},
  {uid: 'i2', realm: 'intl', enabled: false, credits: {remain: 50}},
  {uid: 'i3', realm: 'intl', enabled: true,  credits: {remain: 25}, dailyLimitBlocked: true},
  {uid: 'i4', realm: 'intl', enabled: true,  credits: {remain: 5},  creditLimitReached: true},
  // 没有积分数据的账号不参与求和，也不把「可用」打成 0
  {uid: 'i5', realm: 'intl', enabled: true,  credits: null},
  // 国内版：正常 200 + 停用 30 → 总 230 / 可用 200
  {uid: 'c1', realm: 'cn', enabled: true,  credits: {remain: 200}},
  {uid: 'c2', realm: 'cn', enabled: false, credits: {remain: 30}},
];

api.updateUI();

function text(id){ const n = el(id); return n ? String(n.textContent) : ''; }
/* innerHTML 设置在假 DOM 上不反映到 textContent，走 innerHTML 读。 */
function inner(id){ const n = el(id); return n ? String(n.innerHTML) : ''; }

assert.ok(html.includes('可用积分'), '卡片应有「可用积分」标签');
assert.ok(html.includes('>账号<'), '卡片底栏应有「账号」标签');
assert.strictEqual(text('tabIntlCredits'), '180', '国际版总剩余应为全部账号之和');
assert.strictEqual(text('tabIntlAvailCred'), '100', '国际版可用应排除停用与触发护栏的账号: ' + text('tabIntlAvailCred'));
assert.ok(inner('tabIntlAccts').includes('>2</b>/5'), '账号计数应与可用同口径（2/5）: ' + inner('tabIntlAccts'));
assert.strictEqual(text('sharePctIntl'), '56%', '进度百分比应为 100/180 ≈ 56%');
assert.strictEqual(text('tabIntlKeyBadge'), '0 个', '底栏 Key 数应显示 N 个');

assert.strictEqual(text('tabCnCredits'), '230', '国内版总剩余应为全部账号之和');
assert.strictEqual(text('tabCnAvailCred'), '200', '国内版可用应排除停用账号: ' + text('tabCnAvailCred'));
assert.ok(inner('tabCnAccts').includes('>1</b>/2'), '国内版账号计数应为 1/2');

/* 全都没有积分数据时显示「—」，可用也不显示成 0 */
window.ACCOUNTS = [{uid: 'x1', realm: 'intl', enabled: true, credits: null}];
api.updateUI();
assert.strictEqual(text('tabIntlCredits'), '—', '没有积分数据时总剩余显示 —');
assert.strictEqual(text('tabIntlAvailCred'), '—', '没有积分数据时可用显示 —');

/* ---- 回归：已失效凭证账号不得计入卡片可用积分 / 可用账号数 / 临期黄条 ---- */

window.ACCOUNTS = [];
for(let i = 0; i < 17; i++){
  window.ACCOUNTS.push({uid: 'ok' + i, realm: 'cn', enabled: true, credits: {remain: 100}});
}
for(let i = 0; i < 3; i++){
  window.ACCOUNTS.push({uid: 'rsv' + i, realm: 'cn', enabled: true, reserveBlocked: true, credits: {remain: 50}});
}
for(let i = 0; i < 5; i++){
  window.ACCOUNTS.push({
    uid: 'dead' + i, realm: 'cn', enabled: true, tokenExpired: true, expiresIn: 'expired',
    refreshRevoked: true, refreshRevocationConfirmed: true,
    credits: {remain: 200, packages: [{remain: 50, days_left: 6}]},
  });
}
api.updateUI();
assert.strictEqual(text('tabCnCredits'), '2,850', '总剩余仍含全部账号（含停用/失效）');
assert.strictEqual(text('tabCnAvailCred'), '1,700',
  '可用积分必须排除凭证已失效的账号（不能把死号里的积分算成可用）: ' + text('tabCnAvailCred'));
assert.ok(inner('tabCnAccts').includes('>17</b>/25'),
  '卡片 N/M 账号数应与可用口径一致（17/25）而非把失效号算成可用: ' + inner('tabCnAccts'));
assert.strictEqual(el('tabCnExpiring7').dataset.empty, '1',
  '可用账号无临期包、只有失效死号有临期包时，7 天到期黄条应隐藏');

/* 健康号确实有临期包时正常显示，但仍只统计健康号的临期部分 */
const fakeExpNum = {textContent: ''};
el('tabCnExpiring7').querySelector = sel => (sel === '.credit-exp7-num' ? fakeExpNum : null);
window.ACCOUNTS[0].credits.packages = [{remain: 20, days_left: 3}];
api.updateUI();
assert.strictEqual(el('tabCnExpiring7').dataset.empty, '0', '有健康临期包时黄条显示');
assert.strictEqual(fakeExpNum.textContent, '20',
  '临期积分只加总可用账号的包，不含失效死号的临期包: ' + fakeExpNum.textContent);

/* 账号封禁与确认吊销同样不计入可用 */
window.ACCOUNTS = [
  {uid: 'b1', realm: 'cn', enabled: true, accountBanned: true, credits: {remain: 300}},
  {uid: 'b2', realm: 'cn', enabled: true, refreshRevocationConfirmed: true, credits: {remain: 200}},
  {uid: 'ok', realm: 'cn', enabled: true, credits: {remain: 100}},
];
api.updateUI();
assert.strictEqual(text('tabCnAvailCred'), '100', '封禁与确认吊销账号不计入可用积分');
assert.ok(inner('tabCnAccts').includes('>1</b>/3'), '封禁与确认吊销账号不计入可用账号数');

/* 短暂限流冷却（inCooldown）不把积分金额扣出「可用积分」，但账号 N/M 与右侧健康可用口径一致 */
window.ACCOUNTS = [
  {uid: 'c1', realm: 'cn', enabled: true, inCooldown: true, credits: {remain: 300, packages: [{remain: 40, days_left: 2}]}},
  {uid: 'c2', realm: 'cn', enabled: true, credits: {remain: 100}},
  {uid: 'dead', realm: 'cn', enabled: true, tokenExpired: true, authFailed401: true, credits: {remain: 999, packages: [{remain: 999, days_left: 1}]}},
];
el('tabCnExpiring7').querySelector = sel => (sel === '.credit-exp7-num' ? fakeExpNum : null);
api.updateUI();
assert.strictEqual(text('tabCnAvailCred'), '400', '短暂冷却账号的积分仍计入可用积分金额（不随冷却跳动），死号 999 不计入: ' + text('tabCnAvailCred'));
assert.strictEqual(fakeExpNum.textContent, '40', '冷却账号的临期包仍计入临期提醒，死号的 999 不计入: ' + fakeExpNum.textContent);
assert.strictEqual(el('tabCnExpiring7').dataset.empty, '0', '有可用临期包时黄条正常显示');
assert.ok(inner('tabCnAccts').includes('>1</b>/3'), '冷却账号不计入健康可用 N/M（1/3），与右侧「可用」一致: ' + inner('tabCnAccts'));

/* 区域卡片底部明细拆分：正常 / 异常 / 停用 / 共（吊销与封禁即使已自动禁用仍归异常） */
window.ACCOUNTS = [
  {uid: 'ok1', realm: 'cn', enabled: true, credits: {remain: 100}},
  {uid: 'ok2', realm: 'cn', enabled: true, credits: {remain: 100}},
  {uid: 'rev1', realm: 'cn', enabled: false, refreshRevoked: true, refreshRevocationConfirmed: true, tokenExpired: true, credits: {remain: 100}},
  {uid: 'ban1', realm: 'cn', enabled: false, accountBanned: true, credits: {remain: 100}},
  {uid: 'cool1', realm: 'cn', enabled: true, inCooldown: true, credits: {remain: 100}},
  {uid: 'off1', realm: 'cn', enabled: false, credits: {remain: 100}},
  {uid: 'iok1', realm: 'intl', enabled: true, credits: {remain: 50}},
];
api.updateUI();
const cnDetail = inner('tabCnAcctsDetail');
assert.ok(cnDetail.includes('正常 2'), '国内版应显示正常 2: ' + cnDetail);
assert.ok(cnDetail.includes('rc-sub-bad') && cnDetail.includes('异常 3'), '吊销/封禁(即便已禁用)与冷却应归异常 3 并标红: ' + cnDetail);
assert.ok(cnDetail.includes('停用 1'), '仅人工停用且凭证正常应显示停用 1: ' + cnDetail);
assert.ok(cnDetail.includes('共 6'), '应显示总计共 6: ' + cnDetail);
assert.strictEqual(el('tabCnAcctsDetail').title, '正常 2 · 异常 3 · 停用 1 · 共 6');
const intlDetail = inner('tabIntlAcctsDetail');
assert.ok(intlDetail.includes('正常 1'), '国际版应显示正常 1: ' + intlDetail);
assert.ok(intlDetail.includes('rc-sub-zero') && intlDetail.includes('异常 0'), '无异常时应显示异常 0 且使用 rc-sub-zero: ' + intlDetail);
assert.ok(!intlDetail.includes('停用 '), '无停用账号时不赘述停用项: ' + intlDetail);
assert.ok(intlDetail.includes('共 1'), '国际版应显示共 1: ' + intlDetail);

console.log('_test_credits_dimensions.js: all assertions passed');

/* P0-2 UI 可观测性测试：
 *   1. accountMatchesFilters 支持 non_renewable（不可续期 / 凭证失效）快捷筛选；
 *   2. appendModelFallbackRule 能把备选模型追加/去重写入 #setModelFallbackChains；
 *   3. dashboard.html 包含抢救记忆清空入口、模型下拉 datalist 与最近请求「降级自」徽章。
 *
 * Run with: node tests/_test_p0_ui.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

dom.installDom({
  fetch: () => Promise.resolve({
    status: 200, ok: true,
    json: () => Promise.resolve({}),
    text: () => Promise.resolve('{}'),
  }),
});

const srcEl = document.getElementById('mfQuickSource');
const dstEl = document.getElementById('mfQuickTarget');
const boxEl = document.getElementById('setModelFallbackChains');
document.getElementById('mfModelOptions');
srcEl.value = 'claude-sonnet-4-5';
dstEl.value = 'deepseek-v4.1-flash';
boxEl.value = '';

const api = new Function(script + `
  return {
    ACCOUNT_FILTERS: ACCOUNT_FILTERS,
    accountMatchesFilters: accountMatchesFilters,
    appendModelFallbackRule: appendModelFallbackRule,
    refreshModelFallbackOptions: refreshModelFallbackOptions,
  };`)();

function check(label, ok, detail) {
  assert.ok(ok, label + (detail === undefined ? '' : ' -> ' + detail));
}

/* ---- 1. 不可续期 / 凭证失效快捷筛选 --------------------------------------- */
api.ACCOUNT_FILTERS.query = '';
api.ACCOUNT_FILTERS.group = '';
api.ACCOUNT_FILTERS.errorCode = '';
api.ACCOUNT_FILTERS.status = 'non_renewable';

check('匹配 nonRenewable=true',
  api.accountMatchesFilters({uid: '1', enabled: true, nonRenewable: true}));
check('匹配 refreshRevoked=true',
  api.accountMatchesFilters({uid: '2', enabled: true, refreshRevoked: true}));
check('匹配 tokenExpired=true',
  api.accountMatchesFilters({uid: '3', enabled: true, tokenExpired: true}));
check('排除正常健康账号',
  !api.accountMatchesFilters({uid: '4', enabled: true, nonRenewable: false, expiresIn: '6d'}));

/* ---- 2. 6004 降级链快捷加入与去重 ----------------------------------------- */
api.appendModelFallbackRule();
check('首次加入规则写入文本框并清空目标框',
  boxEl.value === 'claude-sonnet-4-5 = deepseek-v4.1-flash' && dstEl.value === '',
  boxEl.value);

dstEl.value = 'glm-5.3';
api.appendModelFallbackRule();
check('同源模型追加第二个备选目标',
  boxEl.value === 'claude-sonnet-4-5 = deepseek-v4.1-flash, glm-5.3',
  boxEl.value);

dstEl.value = 'glm-5.3';
api.appendModelFallbackRule();
check('重复备选目标自动去重',
  boxEl.value === 'claude-sonnet-4-5 = deepseek-v4.1-flash, glm-5.3',
  boxEl.value);

/* ---- 3. 页面标记完整接线 -------------------------------------------------- */
check('存在 11-128 抢救记忆计数与清空按钮',
  html.includes('id="setContentRescueStats"') && html.includes('onclick="resetContentRescue(this)"'));
check('存在模型快捷选择器与 datalist',
  html.includes('id="mfQuickSource"') && html.includes('id="mfModelOptions"') && html.includes('appendModelFallbackRule()'));
check('状态筛选框包含 non_renewable 选项',
  html.includes('<option value="non_renewable">不可续期 / 凭证失效</option>'));
check('最近请求列表包含降级自标注逻辑',
  script.includes('r.fallback_from') && script.includes('降级自 '));

console.log('p0 ui assertions passed');

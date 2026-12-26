/* 本轮 UI 修正的结构契约：账号告警/积分、用量明细列配置与单一滚动上下文。 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const html = dashboardHtml();
const script = dashboardScript();

assert.ok(/\.cool-list\{display:flex;flex-direction:column/.test(html), '账号告警应纵向排列');
assert.ok(/table\.account-cards td\[data-label="账号"\] \.cool-pill\{display:block;width:100%/.test(html), '告警 pill 应在账号列内收敛');
assert.ok(/\.acct-actions-row\{flex-wrap:nowrap;max-width:none\}/.test(html), '桌面操作区应保持原来的两行紧凑布局');
// 表格宽度跟随容器（width:100%），只有窄到放不下才横向滚动；列宽按内容定，
// 不再写死一个大 min-width 让右侧被裁掉。
assert.ok(/table\.account-cards\{table-layout:fixed;width:100%;min-width:1180px\}/.test(html),
  '桌面账号表应跟随容器宽度，min-width 只作横向滚动的兜底');
assert.ok(/@media \(min-width:1280px\)[\s\S]*?col\.acct-col-tags\{width:19%\}/.test(html)
  && /@media \(min-width:1280px\)[\s\S]*?col\.acct-col-status\{width:5\.5%\}/.test(html)
  && /@media \(min-width:1280px\)[\s\S]*?col\.acct-col-runtime\{width:7%\}/.test(html)
  && /@media \(min-width:1280px\)[\s\S]*?col\.acct-col-recover\{width:9%\}/.test(html)
  && /@media \(min-width:1280px\)[\s\S]*?col\.acct-col-usage\{width:10%\}/.test(html),
  '标签到用量各列应共享同一套宽屏比例');
// 勾选列始终渲染，所以「勾选 / 版本 / 账号」三列常驻吸附，偏移固定为 0 / 32 / 94。
assert.ok(/table\.account-cards th:nth-child\(1\),\s*table\.account-cards tbody tr:not\(\.cool-row\) td:nth-child\(1\)\{[^}]*position:sticky;left:0/.test(html),
  '勾选列应固定在左侧');
assert.ok(/table\.account-cards th:nth-child\(2\),\s*table\.account-cards tbody tr:not\(\.cool-row\) td:nth-child\(2\)\{[^}]*position:sticky;left:32px/.test(html),
  '版本列应固定在勾选列右侧');
assert.ok(/table\.account-cards th:nth-child\(3\),\s*table\.account-cards tbody tr:not\(\.cool-row\) td:nth-child\(3\)\{[^}]*position:sticky;left:94px/.test(html),
  '账号列应固定在版本列右侧');
assert.ok(/table\.account-cards tbody tr:not\(\.cool-row\):hover td:nth-child\(1\),\s*table\.account-cards tbody tr:not\(\.cool-row\):hover td:nth-child\(2\),\s*table\.account-cards tbody tr:not\(\.cool-row\):hover td:nth-child\(3\)\{background:var\(--panel2\)\}/.test(html),
  '左侧固定列悬停时应跟随行背景，不能露出白块');
assert.ok(/td\.acct-actions\{white-space:normal;min-width:252px;width:252px;position:sticky/.test(html), '操作列应固定在可视区域右侧');
assert.ok(/@media \(max-width:640px\)[\s\S]*?td\.acct-actions\{position:static/.test(html), '移动端应取消操作列 sticky');
assert.ok(/@media \(max-width:640px\)[\s\S]*?table\.account-cards td:nth-child\(1\),\s*table\.account-cards td:nth-child\(2\)\{position:static;left:auto/.test(html),
  '移动端卡片布局应取消左侧固定列');
// 勾选：最左侧独立复选框列 + 表头全选框（全选只在表头，没有独立按钮）。
// 表头与行都由 renderAccounts() 用字符串拼出，所以查 script 而不是 html。
assert.ok(/class="acct-check"/.test(script)
      && /id="acctSelAll"[^>]*onchange="toggleAcctSelAll\(this\)"/.test(script),
  '账号表头缺少全选勾选框');
assert.ok(/<td class="acct-check"[^>]*>/.test(script), '账号行缺少勾选列单元格');
assert.ok(!/id="btnSelectFiltered"/.test(html),
  '「全选筛选结果」独立按钮应已移除（全选只在表头复选框）');
assert.ok(/\.acct-name-row\{[^}]*flex-wrap:wrap/.test(html), '账号名行应允许徽章换行，不能把昵称挤成 0 宽');
assert.ok(/\.acct-name\{[^}]*flex:1 1 80px;[^}]*min-width:72px/.test(html), '昵称应保留最小可见宽度，不能被备注/分组徽章压没');

assert.ok(html.includes('class="credit-stack"'), '积分应使用分层容器');
assert.ok(html.includes('class="credit-main"'), '积分主值应单独一行');
assert.ok(html.includes('class="credit-meta"'), '到期/明细应位于积分下一层');
assert.ok(script.indexOf('credit-main') < script.indexOf('credit-meta'), '积分主值应先于明细层渲染');
assert.ok(script.includes('7天内到期'), '保留七天到期徽章');
assert.ok(script.includes('openCreditsDetail(&quot;'), '保留积分明细入口');
assert.ok(/const modalBody = m && m\.querySelector\("\.modal-bd"\);\s*\n\s*if\(modalBody\) modalBody\.scrollTop = 0;/.test(script),
  '积分明细弹窗每次打开都应把 .modal-bd 滚回顶部');

assert.ok(script.includes("const DIM_LAYOUT_KEY = 'wb-analytics-dim-layout-v1'"), '列配置应使用版本化本地存储 key');
assert.ok(script.includes("localStorage.getItem(DIM_LAYOUT_KEY + ':' + dim)"), '列配置应按维度读取');
assert.ok(script.includes('function visibleDimColumns(dim)'), '应按稳定字段生成可见列');
assert.ok(script.includes('data-dim-col'), '表头/列配置应使用稳定字段 id');
assert.ok(script.includes('dimColumnsMenu'), '应存在列设置菜单');
assert.ok(script.includes('hidden.delete(\'who\')'), '账号/首列不可隐藏');
assert.ok(!/section\.panel \.pbody\{overflow-y:auto;max-height:calc/.test(html), '不应再有 pbody 纵向嵌套滚动');
assert.ok(/#pageAnalytics \.recent-list\{display:flex;flex-direction:column;max-height:260px;overflow-y:auto[^}]*\}/.test(html), '最近请求应带 max-height + 内部纵向滚动');
assert.ok(/#pageAnalytics \.maingrid\{[^}]*align-items:stretch\}/.test(html), '主区两栏底部对齐');
assert.ok(/#modelsTable\{table-layout:fixed\}/.test(html), '网关模型清单应固定布局占满宽度');
assert.ok(/#modelsTable th,#modelsTable td\{white-space:nowrap;overflow:hidden;text-overflow:ellipsis\}/.test(html), '模型清单单元格不应换行');
assert.ok(/@media \(max-width:640px\)[\s\S]*?#pageGateway \.next-source-badge\{\s*display:flex;\s*flex-wrap:wrap;[^}]*width:100%/.test(html),
  '移动端模型页数据源徽章应允许换行并收在容器内');
assert.ok(/@media \(max-width:640px\)[\s\S]*?#pageGateway #modelsTable\{\s*min-width:0 !important;\s*table-layout:auto;\s*\}[\s\S]*?#pageGateway #modelsTable :is\(td,th\):is\(:first-child,[\s\S]*?:nth-child\(10\)\)\{\s*width:auto !important;\s*\}/.test(html),
  '移动端模型表应重置桌面固定列宽为 auto 并恢复卡片流式宽度');

const check = (label, cond, extra) => {
  assert.ok(cond, label + (extra ? '  [' + extra + ']' : ''));
};

// 1. 表头与语言切换的 CSS 契约。
check('the header gains a 备注 column',
      /<th[^>]*>备注<\/th>/.test(html), html.slice(0, 200));
check('the header explains where the note comes from',
      html.includes('title="WorkBuddy 模型目录自带的模型说明"'));
check('English UI hides the Chinese copy',
      html.includes('html[data-lang="en"] #modelsTable .model-desc-zh{display:none}'));
check('Chinese UI hides the English copy',
      html.includes('html:not([data-lang="en"]) #modelsTable .model-desc-en{display:none}'));
check('collapsed mobile rows keep model capabilities visible',
      html.includes('.catalog-model-row:not(.model-expanded)>td:nth-child(n+6)'));
check('the sort table knows the new column',
      /modelsTable:\s*\['text', 'text', 'text', 'num'/.test(script));

// 2. 渲染。
const dom = require('./_dom_stub.js');
const tbody = dom.makeElement('tbody');
dom.installDom({
  querySelector: {'#modelsTable tbody': tbody},
  fetch: () => {
    const payload = {current: 'intl', accounts: [], slots: [], data: [],
                     results: [], byAccount: []};
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  },
});

const api = new Function(script + `
  window.updateUI = updateUI;
  window.toast = toast;
  return { cellSortValue, renderAvailableModels, setFilter: v => { MODEL_CATALOG_FILTER = v; } };`)();

const render = models => {
  global.MODELS_DATA = models;
  window.MODELS_DATA = models;
  api.renderAvailableModels();
  return tbody.innerHTML;
};
const noteCell = out => {
  const m = /data-label="备注">([\s\S]*?)<\/td>/.exec(out);
  return m ? m[1] : '';
};

window.VIEW_REALM = 'intl';
window.MODEL_ALIASES_ENABLED = false;

// 2a. 两种语言都在同一格里，各带完整文本的 title。
let out = render([{
  id: 'hy3-x',
  description_zh: '混元思考模型，具有增强的推理能力',
  description_en: "Hunyuan's thinking model with enhanced reasoning capabilities",
}]);
let cell = noteCell(out);
check('the Chinese copy is rendered', cell.includes('混元思考模型，具有增强的推理能力'), cell);
check('the English copy is rendered',
      cell.includes("Hunyuan's thinking model with enhanced reasoning capabilities"), cell);
check('both copies are marked so the translator leaves them alone',
      (cell.match(/data-no-i18n/g) || []).length === 2, cell);
check('the full Chinese text rides the title',
      cell.includes('title="混元思考模型，具有增强的推理能力"'), cell);

// 2b. 只有中文：英文界面显示「—」，不拿中文冒充英文。
out = render([{id: 'zh-only', description_zh: '只有中文说明'}]);
cell = noteCell(out);
check('Chinese-only keeps the Chinese copy', cell.includes('只有中文说明'), cell);
check('Chinese-only falls back to a dash in the English span',
      /class="model-desc-en"[^>]*>—<\/span>/.test(cell), cell);

// 2c. 只有老的 description：两种语言都用它兜底。
out = render([{id: 'legacy', description: '旧字段说明'}]);
cell = noteCell(out);
check('the legacy description feeds both languages',
      /class="model-desc-zh"[^>]*>旧字段说明<\/span>/.test(cell)
      && /class="model-desc-en"[^>]*>旧字段说明<\/span>/.test(cell), cell);

// 2d. 什么都没有：显示「—」。
out = render([{id: 'empty'}]);
cell = noteCell(out);
check('no description renders a dash', (cell.match(/—/g) || []).length === 2, cell);

// 2e. 中文说明可被筛选框搜到。
api.setFilter('混元');
out = render([
  {id: 'hy3-x', description_zh: '混元思考模型，具有增强的推理能力'},
  {id: 'other', description_zh: '其它模型'},
]);
check('the filter matches the Chinese description',
      out.includes('hy3-x') && !out.includes('>other<'), out.slice(0, 300));
api.setFilter('');

// 2f. 空态 colspan 跟着列数走：备注多一列，连通性多一列，对外名称列在开关打开时再多一列。
out = render([]);
check('empty table spans 11 columns when aliases are off',
      out.includes('colspan="11"'), out);
window.MODEL_ALIASES_ENABLED = true;
out = render([]);
check('empty table spans 12 columns when aliases are on',
      out.includes('colspan="12"'), out);
window.MODEL_ALIASES_ENABLED = false;


const desc = {
  classList: {contains: cls => cls === 'model-desc-cell'},
  querySelector: sel => ({textContent: sel === '.model-desc-en' ? 'English' : '中文'}),
};
for (const [lang, expected] of [['en', 'English'], ['zh', '中文']]) {
  document.documentElement.setAttribute('data-lang', lang);
  check('sort uses the visible description in ' + lang, api.cellSortValue(desc, 'text') === expected);
}
cell = noteCell(render([{id: 'escaped', description_en: '<b>"A&B"</b>'}]));
check('note text and title are escaped', !cell.includes('<b>') && cell.includes('&lt;b&gt;&quot;A&amp;B&quot;&lt;/b&gt;'), cell);

console.log('_test_ui_layout_refinements.js: all assertions passed');

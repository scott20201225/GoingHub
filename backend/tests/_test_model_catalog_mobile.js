/* 模型清单的窄屏布局与文案回归套件。
 *
 * 钉住四件事：
 *   1. 工具栏在 ≤700px 折叠：搜索框右侧有折叠按钮（.model-filter-toggle），
 *      默认收起 #modelPickActions，展开才显示全选/刷新等；桌面端保持原样；
 *   2. 按钮文案精简：「刷新模型清单」→「刷新清单」、「批量测试连通性」→
 *      「批量测通」，来源横幅与英文/繁体词典同步；
 *   3. 窄屏（≤640px）模型卡片三行：多选框+模型 ID 第一行、能力标签+「详情」
 *      第二行、消费倍率与账户类型徽章第三行；
 *   4. toggleModelCatalogActions 切换 .model-filter-open 并同步 aria 状态。
 *
 * Run with Node: node tests/_test_model_catalog_mobile.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();

let checks = 0;
function check(label, ok, detail) {
  checks++;
  assert.ok(ok, label + (detail === undefined ? '' : '  -> ' + detail));
}

function blockAfter(marker) {
  const start = html.indexOf(marker);
  if (start < 0) return '';
  let depth = 0;
  let i = html.indexOf('{', start);
  const from = i;
  for (; i < html.length; i++) {
    if (html[i] === '{') depth++;
    else if (html[i] === '}') {
      depth--;
      if (depth === 0) return html.slice(from, i + 1);
    }
  }
  return html.slice(from);
}

/* 1. 工具栏窄屏折叠。 */
check('基线存在折叠头与折叠按钮',
  html.includes('.model-filter-head{display:contents}')
  && html.includes('.model-filter-toggle{display:none}'),
  'desktop keeps the toggle hidden via display:contents/none');
const toolbar700 = blockAfter('@media (max-width:700px){\n  :is(.model-catalog-toolbar){flex-direction:column;align-items:stretch}');
check('≤700px 折叠头排成一行',
  /:is\(\.model-catalog-toolbar\) \.model-filter-head\{display:flex;align-items:stretch;gap:8px;width:100%\}/.test(toolbar700),
  'search box and toggle share one row');
check('≤700px 折叠按钮显示为图标按钮',
  /\.model-filter-toggle\{display:flex/.test(toolbar700),
  'the toggle is only visible on narrow screens');
check('≤700px 默认隐藏操作按钮组',
  /:is\(\.model-catalog-toolbar\):not\(\.model-filter-open\) #modelPickActions\{display:none!important\}/.test(toolbar700),
  'actions stay collapsed until the toggle is opened');
check('≤700px 搜索框不再按 240px 高度撑开',
  /:is\(\.model-catalog-toolbar\) \.console-search\{flex:0 0 auto;min-width:0;width:100%;max-width:none;height:auto;min-height:34px\}/.test(toolbar700),
  'column direction turns flex-basis into height');
check('折叠按钮有展开/收起状态样式',
  /\.model-filter-toggle\[aria-expanded="true"\] \.model-filter-chevron\{transform:rotate\(180deg\)\}/.test(toolbar700),
  'the chevron flips when expanded');
const next700 = blockAfter('@media (max-width:700px){\n  html[data-ui="next"] #pageGateway #gatewayModelsSection > .model-catalog-toolbar .model-filter-head #modelCatalogFilter');
check('新主题 ≤700px 搜索框在折叠头里自适应宽度',
  /#modelCatalogFilter\{[^}]*flex:1 1 auto/.test(next700)
  && /#modelCatalogFilter\{[^}]*width:auto/.test(next700)
  && /#modelCatalogFilter\{[^}]*height:auto/.test(next700),
  'next theme ID selector must yield to the toggle');

/* 2. 工具栏 HTML 与文案。 */
check('工具栏有折叠按钮且初始收起',
  /class="model-filter-toggle"[^>]*id="modelFilterToggle"/.test(html)
  && /id="modelFilterToggle"[^>]*aria-expanded="false"/.test(html),
  'the toggle starts collapsed');
check('折叠按钮控制操作按钮组',
  /id="modelFilterToggle"[^>]*aria-controls="modelPickActions"/.test(html),
  'aria-controls must point at the action group');
check('刷新按钮文案为「刷新清单」',
  />刷新清单<\/button>/.test(html) && !/>刷新模型清单<\/button>/.test(html),
  'the refresh button label is shortened');
check('批量按钮文案为「批量测通」',
  />批量测通<\/button>/.test(html) && !/>批量测试连通性<\/button>/.test(html),
  'the batch test button label is shortened');
check('来源横幅提示同步新文案',
  html.includes('点「刷新清单」可立即从上游更新')
  && html.includes('建议点击「刷新清单」获取最新数据')
  && !html.includes('点「刷新模型清单」')
  && !html.includes('建议点击「刷新模型清单」'),
  'banner tips must match the renamed button');
check('按钮运行态文案同步新文案',
  !script.includes("btn.textContent = '批量测试连通性'")
  && script.includes("btn.textContent = '批量测通'"),
  'toggleBatchTestModels resets the label to 批量测通');
check('英文词典同步新文案',
  /'刷新清单': 'Refresh catalog'/.test(html)
  && /'批量测通': 'Batch test connectivity'/.test(html)
  && /'展开操作': 'Show actions'/.test(html)
  && /'收起操作': 'Hide actions'/.test(html),
  'EN dictionary must cover the renamed buttons and toggle labels');
check('繁体词典同步新文案',
  /"刷新清单": "重新整理清單"/.test(html)
  && /"批量测通": "批次測通"/.test(html)
  && /"展开操作": "展開操作"/.test(html)
  && /"收起操作": "收起操作"/.test(html),
  'Traditional dictionary must cover the renamed buttons and toggle labels');

/* 3. 折叠交互函数。 */
const toggleAt = script.indexOf('function toggleModelCatalogActions(');
const toggleEnd = script.indexOf('\nfunction ', toggleAt + 10);
const toggleBody = script.slice(toggleAt, toggleEnd > toggleAt ? toggleEnd : undefined);
check('存在 toggleModelCatalogActions',
  toggleAt >= 0 && /classList\.toggle\('model-filter-open'/.test(toggleBody),
  'the handler must toggle the class the CSS keys off');
check('折叠按钮从自身所在工具栏取状态',
  /btn\.closest\('\.model-catalog-toolbar'\)/.test(toggleBody),
  'must not rely on the first toolbar in the document');
check('折叠按钮切换 aria 与文案',
  /setAttribute\('aria-expanded', open \? 'true' : 'false'\)/.test(toggleBody)
  && /const label = open \? '收起操作' : '展开操作';/.test(toggleBody),
  'aria-label and title must flip with the state');

/* 4. 窄屏模型卡片三行。 */
const card640 = blockAfter('@media (max-width:640px){\n  #modelsTable .catalog-model-row:not(.model-expanded)>td:nth-child(n+6){display:none}');
check('窄屏模型卡片 ID 格改为可换行 flex',
  /#modelsTable \.catalog-model-row td\.model-id-cell\{grid-column:1\/-1;display:flex;flex-wrap:wrap;/.test(card640),
  'the card needs a wrapping flex container for three lines');
check('多选框+模型 ID 占满第一行',
  /#modelsTable \.catalog-model-row td\.model-id-cell label\{flex:1 1 100%;/.test(card640),
  'checkbox and model id must own the first line');
check('能力标签在第二行、详情靠右',
  /#modelsTable \.catalog-model-row td\.model-id-cell \.model-id-tags\{flex:1 1 auto;min-width:0;margin-top:0;padding-left:0\}/.test(card640)
  && /#modelsTable \.catalog-model-details\{display:inline-flex;flex:0 0 auto;min-height:32px;padding:4px 7px;margin-inline-start:auto\}/.test(card640),
  'tags and the details button share the second line');
check('消费倍率独占第三行',
  /#modelsTable \.catalog-model-row td\.rate-cell\{grid-column:1\/-1\}/.test(card640),
  'the rate cell must span the full card row');
check('账户类型徽章挪到第三行',
  /#modelsTable \.catalog-model-row td\.model-id-cell \.model-realm-tag\{display:none!important\}/.test(card640)
  && /#modelsTable \.catalog-model-row td\.rate-cell \.model-realm-mobile\{display:inline-flex/.test(card640),
  'realm badge moves from the id cell to the rate cell on narrow screens');
check('账户类型徽章有桌面/窄屏两份副本',
  /class="badge mini model-realm-tag"/.test(script)
  && /class="badge mini model-realm-mobile"/.test(script)
  && /class="rate-cell" data-label="消费倍率">' \+ credBadge \+ realmBadgeMobile/.test(script),
  'rate cell must render the mobile realm badge');

/* 5. 手机壳（≤860px）隐藏重复的「模型清单」标题、说明与数据来源横幅。 */
const mobile860 = blockAfter('@media (max-width:860px){\n  html[data-ui="next"] #pageGateway #gatewayModelsSection > .model-catalog-toolbar{');
check('≤860px 隐藏重复的「模型清单」标题',
  /#gatewayModelsSection > \.tw-section-head > h2\.next-models-heading > span[\s\S]*?display:\s*none!important/.test(mobile860)
  && /#gatewayModelsSection > \.tw-section-head > h2\.next-models-heading > #modelsRealmTag[\s\S]*?display:\s*none!important/.test(mobile860),
  'the topbar already shows 模型目录; hide the duplicated heading and realm suffix');
check('≤860px 隐藏标题下的说明文字',
  /#gatewayModelsSection > \.tw-section-head > \.tw-inline-actions[\s\S]*?display:\s*none!important/.test(mobile860),
  'the long description is redundant on phones');
check('≤860px 隐藏数据来源横幅',
  /#gatewayModelsSection > #modelsSourceLine[\s\S]*?display:\s*none!important/.test(mobile860),
  'the source badge is redundant on phones');
check('≤860px 保留已选计数与工具栏',
  !/#availModelCount[^{]*\{[^}]*display:\s*none/.test(mobile860)
  && !/#modelCatalogFilter[^{]*\{[^}]*display:\s*none/.test(mobile860),
  'count badge and search box must remain visible on phones');

console.log('ok - model catalog mobile (' + checks + ' checks)');

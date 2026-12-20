/* 总览出口卡片布局：宽屏横排，窄屏纵向。
 *
 * v2.3.0 的 Tailwind 收口把容器上的 inline grid 删掉了，但公共样式只保留了
 * gap / margin，结果国际版、国内版和「网关默认出口」三张卡片纵向堆叠。
 * 这里直接锁定计算样式，避免再次把「功能还在」误当成「旧版布局已恢复」。
 *
 * Run with Node: node tests/_test_overview_realm_cards_layout.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml} = require('./_dashboard_source.js');

const html = dashboardHtml();

function ruleFor(selector, media) {
  const scope = media
    ? new RegExp('@media\\s*\\(' + media + '\\)\\s*\\{([\\s\\S]*?)\\n\\}', 'm').exec(html)
    : null;
  const source = media ? (scope && scope[1]) || '' : html;
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = new RegExp(escaped + '\\s*\\{([^}]*)\\}', 'm').exec(source);
  return match ? match[1] : '';
}

const base = ruleFor('.realm-cards-grid');
assert.ok(/display\s*:\s*grid/.test(base),
  '总览出口卡片容器必须是 grid；否则三张卡片会纵向堆叠');
assert.ok(/grid-template-columns\s*:\s*repeat\(auto-fit\s*,\s*minmax\(280px\s*,\s*1fr\)\)/.test(base),
  '宽屏应使用 repeat(auto-fit,minmax(280px,1fr))，与 v2.2.3 的横排规则一致');
assert.ok(/gap\s*:\s*14px/.test(base), '卡片间距应保持 14px');
assert.ok(/margin-bottom\s*:\s*18px/.test(base), '卡片区底部间距应保持 18px');

const medium = ruleFor('.realm-cards-grid', 'max-width:1100px');
assert.ok(/grid-template-columns\s*:\s*repeat\(2\s*,\s*minmax\(0\s*,\s*1fr\)\)\s*!important/.test(medium),
  '中等宽度应两列排列');
assert.ok(/\.realm-cards-grid\s+\.gateway-ctrl\s*\{[^}]*grid-column\s*:\s*span\s*2/.test(html),
  '中等宽度下默认出口卡片应横跨两列');

const narrow = ruleFor('.realm-cards-grid', 'max-width:720px');
assert.ok(/grid-template-columns\s*:\s*1fr\s*!important/.test(narrow),
  '窄屏应单列堆叠');

assert.ok(html.includes('id="tabIntl"') && html.includes('id="tabCn"') &&
          html.includes('id="cardGatewayCtrl"'),
  '国际版、国内版和默认出口三张卡片都必须存在');
assert.ok(html.includes('id="gatewayRealmButtons"') &&
          ['intl', 'cn', 'codearts', 'raccoon'].every(r =>
            new RegExp('data-gateway-opt="' + r + '"[^>]*onclick="setActiveGatewayRealm\\(\'' + r + '\'\\)"').test(html)),
  '默认出口卡片必须为各渠道提供直选切换按钮');

console.log('overview realm card layout assertions passed');

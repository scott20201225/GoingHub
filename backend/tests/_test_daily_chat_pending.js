/* 国际版每日活跃 UI 下线契约检查。
 *
 * 官方已停发每日活跃奖励、改由「Check In for Credits（每日签到）」发放；
 * 面板上原有的每日活跃按钮、卡片、状态块与设置模块必须移除，同时保留
 * 国际版每日签到入口。Run with Node:
 *   node tests/_test_daily_chat_pending.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml} = require('./_dashboard_source.js');

const html = dashboardHtml();

let checks = 0;
function check(label, ok, detail){
  assert.ok(ok, label + (detail === undefined ? '' : '  -> ' + detail));
  checks += 1;
}

for (const id of [
  'btnPageDailyChat',
  'btnPageDailyChatPending',
  'btnDailyChat',
  'btnDailyChatWeb',
  'cardIntlTodayActive',
  'intlTodayActiveState',
  'intlDailyChatPanel',
  'taskDailyChatPreferFlash',
  'setDailyActivity',
  'setDailyChatWeb',
]) {
  check('每日活跃已下线 UI 元素不存在: #' + id, !html.includes('id="' + id + '"'));
}

check('账号页工具栏保留国际版每日签到入口 #btnIntlCheckin',
  /id="btnIntlCheckin"[^>]*onclick="doIntlCheckin\(this\)"/.test(html));
check('任务页保留国际版每日签到入口 #btnPageIntlCheckin',
  /id="btnPageIntlCheckin"[^>]*onclick="doIntlCheckin\(this\)"/.test(html));

console.log('daily chat retirement UI assertions passed (' + checks + ' checks)');

/* 自动化页的结构与手动入口。
 *
 * 页面回答「哪一类自动化现在能手动跑」：
 *
 *   1. 后台调度器（保留独立区块）；
 *   2. 一次性 / 活动福利（成长任务、活动任务、小程序任务）；
 *   3. 每日任务（国际版签到；国内版 Buddy 签到、猫猫旅行、连登、夜猫子）。
 *
 * 行为断言盯住「一键执行每日任务」在单项失败时仍继续跑后面的步骤，并且
 * 导入账号后的每日任务入口不跑国际版签到。Run with Node:
 *   node tests/_test_task_page_sections.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();
let checks = 0;

function check(label, ok, detail){
  assert.ok(ok, label + (detail === undefined ? '' : '  [' + detail + ']'));
  checks += 1;
}

function section(id){
  const start = html.indexOf('<section id="' + id + '"');
  assert.ok(start >= 0, '缺少区块 #' + id);
  const end = html.indexOf('</section>', start);
  assert.ok(end > start, '区块 #' + id + ' 没有闭合');
  return html.slice(start, end + '</section>'.length);
}

const daily = section('sectionDailyTasks');
const growth = section('sectionGrowthTasks');
const tasksPageStart = html.indexOf('<div id="pageTasks"');
const tasksPageEnd = html.indexOf('</div><!-- /pageTasks -->', tasksPageStart);
assert.ok(tasksPageStart >= 0 && tasksPageEnd > tasksPageStart, '缺少 #pageTasks 容器');
const tasksPage = html.slice(tasksPageStart, tasksPageEnd);
const accountsPageStart = html.indexOf('<div id="pageAccounts"');
const accountsPageEnd = html.indexOf('</div><!-- /pageAccounts -->', accountsPageStart);
assert.ok(accountsPageStart >= 0 && accountsPageEnd > accountsPageStart, '缺少 #pageAccounts 容器');
const accountsPage = html.slice(accountsPageStart, accountsPageEnd);

check('每日任务区块标题是「每日任务」',
  /<h2 class="tw-section-title">每日任务<\/h2>/.test(daily));
check('每日任务区块有总入口',
  /<button class="primary" id="btnRunAllDailyTasks" onclick="runAllDailyTasks\(this\)">一键执行每日任务<\/button>/.test(daily));
check('国际版签到在每日任务区块，已下线的每日活跃入口已移除',
  /<button class="primary" id="btnPageIntlCheckin" onclick="doIntlCheckin\(this\)"[^>]*>一键国际版补签<\/button>/.test(daily) &&
  !daily.includes('id="btnPageDailyChat"') &&
  !daily.includes('id="btnPageDailyChatPending"') &&
  !daily.includes('id="taskDailyChatPreferFlash"'));
check('国内版签到仍在每日任务区块',
  /<button class="primary" id="btnPageCheckin" onclick="triggerBuddyCheckin\(this\)"[^>]*>一键国内版补签<\/button>/.test(daily));
check('猫猫旅行是每日任务单项入口',
  /<button\b[^>]*id="btnCatTravel"[^>]*onclick="triggerCatTravel\(this\)">猫猫旅行<\/button>/.test(daily));
check('连登管家是每日任务单项入口',
  /<button\b[^>]*id="btnRunStreakBonus"[^>]*onclick="triggerStreakBonus\(this\)">连登管家与抽奖<\/button>/.test(daily));
check('夜猫子是每日任务单项入口',
  /<button\b[^>]*id="btnRunNightTask"[^>]*onclick="triggerNightTask\(this\)">夜猫子任务<\/button>/.test(daily));
check('每日任务保留国际版签到状态和国内版七项状态',
  daily.includes('id="intlTodayCheckinState"') && !daily.includes('id="intlTodayActiveState"') &&
  daily.includes('class="cn-welfare-summary"') &&
  ['cnTodayCheckinState', 'catState', 'cnTotalGranted', 'stkDays', 'makeupCards', 'lotteryChances', 'nrgBalance']
    .every(id => daily.includes('<dd id="' + id + '">')));
check('每日任务区块豁免 win-capped 限高并取消内部滚动与吸顶首行',
  /body\.win-capped \.main-page :is\([^)]*#sectionDailyTasks[^)]*\)\{max-height:none;overflow:visible\}/.test(html) &&
  /body\.win-capped \.main-page #sectionDailyTasks\{padding-top:18px\}/.test(html) &&
  /body\.win-capped \.main-page #sectionDailyTasks>:first-child\{position:static;background:transparent;padding-top:0;padding-bottom:0;margin-bottom:14px!important\}/.test(html));
check('每日任务区块使用三张独立卡片且保留国际版进度条/选择器与全局错峰标注',
  (daily.match(/class="dt-card\b/g) || []).length === 3 &&
  daily.includes('id="intlCheckinAcctPicker"') &&
  daily.includes('id="dailyIntlTarget"') &&
  daily.includes('id="intlTodayCheckinBar"') &&
  daily.includes('id="intlTodayCheckinPct"') &&
  daily.includes('全局错峰'));
check('国内版账号选择器收进「国内版每日福利」标题栏内',
  daily.indexOf('国内版每日福利') > 0 &&
  daily.indexOf('id="cnCheckinAcctPicker"') > daily.indexOf('国内版每日福利') &&
  daily.indexOf('id="cnCheckinAcctPicker"') < daily.indexOf('id="btnPageCheckin"'));
check('「签到与活跃记录」已移入自动化页底部',
  tasksPage.includes('id="workbuddyActivitySection"') &&
  tasksPage.indexOf('id="workbuddyActivitySection"') > tasksPage.indexOf('id="sectionGrowthTasks"') &&
  !accountsPage.includes('id="workbuddyActivitySection"'));

check('一次性区块标题是「一次性 / 活动福利」',
  /<h2 class="tw-section-title">一次性 \/ 活动福利<\/h2>/.test(growth));
check('一次性区块只有一个总入口',
  /<button class="primary" id="btnRunTasks" onclick="runGrowthTasks\(this\)">一键完成一次性任务<\/button>/.test(growth));
check('一次性区块不包含每日单项按钮',
  !growth.includes('id="btnPageCheckin"') &&
  !growth.includes('id="btnCatTravel"') &&
  !growth.includes('id="btnRunStreakBonus"') &&
  !growth.includes('id="btnRunNightTask"'));
check('一次性区块保留任务表与日志',
  growth.includes('id="growthTable"') && growth.includes('id="taskLogBox"'));

check('任务表过滤每日夜猫子',
  /filter\(t => String\(t\.task_code \|\| ''\) !== 'black_cat'\)/.test(script));
check('两个国内账号选择器共用同一份选中状态',
  /const GROWTH_PICKERS = \[/.test(script) &&
  /key: 'growth'/.test(script) && /key: 'daily'/.test(script) &&
  /function renderGrowthTriggerLabels\(\)/.test(script));
check('调度器保留独立的立即巡检按钮',
  /id="btnTriggerSched" onclick="triggerSchedulerNow\(this\)"/.test(html));

/* ---- 每日总执行：某一步返回 false 时仍继续，并正确汇总 ------------------ */
const start = script.indexOf('async function runAllDailyTasks');
const end = script.indexOf('\nfunction saveGrowthAutoClaim', start);
assert.ok(start >= 0 && end > start, '找不到 runAllDailyTasks，测试需要更新');

const calls = [];
const toasts = [];
const doIntlCheckin = async () => { calls.push('intl-checkin'); return false; };
const triggerBuddyCheckin = async (btn, uid) => { calls.push('checkin:' + uid); return true; };
const triggerCatTravel = async (btn, uid) => { calls.push('cat:' + uid); return true; };
const triggerStreakBonus = async (btn, uid) => { calls.push('streak:' + uid); return false; };
const triggerNightTask = async (btn, uid) => { calls.push('night:' + uid); return true; };
const toast = (msg, kind) => { toasts.push({msg: msg, kind: kind}); };
const elements = {
  btnPageIntlCheckin: {disabled: false},
  btnPageCheckin: {disabled: false},
  btnCatTravel: {disabled: false},
  btnRunStreakBonus: {disabled: false},
  btnRunNightTask: {disabled: false},
};
const document = {getElementById: id => elements[id] || null};

const factory = new Function(
  'document', 'toast', 'doIntlCheckin', 'triggerBuddyCheckin',
  'triggerCatTravel', 'triggerStreakBonus', 'triggerNightTask',
  'let DAILY_BATCH_RUNNING = false;\n' +
  'function btnIdleLabel(b, fb){ return (b && b.textContent) || fb || ""; }\n' +
  script.slice(start, end) + '\nreturn runAllDailyTasks;'
);
const runAll = factory(document, toast, doIntlCheckin,
  triggerBuddyCheckin, triggerCatTravel, triggerStreakBonus, triggerNightTask);

(async () => {
  await runAll({disabled: false, textContent: '一键执行每日任务'}, ['uid-a']);
  check('失败步骤不会中断后续步骤',
    JSON.stringify(calls) === JSON.stringify([
      'intl-checkin', 'checkin:uid-a', 'cat:uid-a', 'streak:uid-a', 'night:uid-a'
    ]), JSON.stringify(calls));
  check('成功与失败分别汇总',
    toasts.length === 1 && toasts[0].kind === 'warn' &&
    /国际版签到：未完成/.test(toasts[0].msg) &&
    !/国际版活跃/.test(toasts[0].msg) &&
    /国内版签到：完成/.test(toasts[0].msg) &&
    /连登管家与抽奖：未完成/.test(toasts[0].msg),
    JSON.stringify(toasts));

  calls.length = 0;
  toasts.length = 0;
  await runAll({disabled: false, textContent: '一键执行每日任务'}, ['uid-a'],
    {skipIntl: true});
  check('导入后每日任务不跑国际版签到',
    !calls.includes('intl-checkin'), JSON.stringify(calls));
  check('导入后仍执行全部国内每日步骤',
    JSON.stringify(calls) === JSON.stringify([
      'checkin:uid-a', 'cat:uid-a', 'streak:uid-a', 'night:uid-a'
    ]), JSON.stringify(calls));

  /* ---- 签到状态卡片：排除企业号、静态 API Key 与封禁账号 --------------- */
  const taStart = script.indexOf('function taskActive(a)');
  const taEnd = script.indexOf('\n/* ── 自动化页的账号选择器', taStart);
  assert.ok(taStart >= 0 && taEnd > taStart, '找不到 taskActive，测试需要更新');
  const cardActStart = script.indexOf('function todayStamp()');
  const cardActEnd = script.indexOf('\nfunction activityStatusChip(', cardActStart);
  assert.ok(cardActStart >= 0 && cardActEnd > cardActStart, '找不到 activityStatusOf，测试需要更新');
  const cardsStart = script.indexOf('function updateTaskPageCheckinCards()');
  const cardsEnd = script.indexOf('\n// 面板拼查询串', cardsStart);
  assert.ok(cardsStart >= 0 && cardsEnd > cardsStart, '找不到 updateTaskPageCheckinCards，测试需要更新');

  const cardEls = {
    intlTodayCheckinState: {innerHTML: '', textContent: '', title: ''},
    cardIntlTodayCheckin: {title: ''},
    intlTodayCheckinPct: {textContent: ''},
    intlTodayCheckinBar: {style: {width: ''}},
    cnTodayCheckinState: {innerHTML: '', textContent: ''},
  };
  const d = new Date();
  const today = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0')
    + '-' + String(d.getDate()).padStart(2, '0');
  const cardWin = {
    ACCOUNTS: [
      {uid: 'intl-personal', realm: 'intl', tasksEnabled: true, lastCheckin: today + ' 09:00:00'},
      {uid: 'intl-ent', realm: 'intl', tasksEnabled: true, enterpriseId: 'ent-1'},
      {uid: 'intl-key', realm: 'intl', tasksEnabled: true, apiKey: true},
      {uid: 'intl-ban', realm: 'intl', tasksEnabled: true, accountBanned: true},
      {uid: 'cn-personal', realm: 'cn', tasksEnabled: true, lastCheckin: today + ' 09:00:00'},
      {uid: 'cn-ent', realm: 'cn', tasksEnabled: true, enterpriseId: 'ent-cn'},
    ],
  };
  const cardDoc = {getElementById: id => cardEls[id] || null};
  const updateCards = new Function(
    'window', 'document', 'ACTIVITY_TODAY',
    'function isAccountRevokedForTasks(a){ return !!(a && !a.apiKey && a.refreshRevocationConfirmed === true); }\n' +
    script.slice(taStart, taEnd) + '\n' +
    script.slice(cardActStart, cardActEnd) + '\n' +
    script.slice(cardsStart, cardsEnd) + '\nreturn updateTaskPageCheckinCards;'
  )(cardWin, cardDoc, {byUidTask: {}});
  updateCards();
  check('国际版今日签到卡片排除企业号/API Key/封禁号并更新进度条',
    cardEls.intlTodayCheckinState.innerHTML.includes('今日已签 (1/1)') &&
    cardEls.intlTodayCheckinPct.textContent === '100%' &&
    cardEls.intlTodayCheckinBar.style.width === '100%',
    cardEls.intlTodayCheckinState.innerHTML + ' / ' + cardEls.intlTodayCheckinPct.textContent);
  check('国内版今日签到卡片排除企业号',
    cardEls.cnTodayCheckinState.innerHTML.includes('今日已领 (1/1)'),
    cardEls.cnTodayCheckinState.innerHTML);
  /* 失败账号显示可点击「失败 N」胶囊 */
  cardWin.ACCOUNTS.push({uid: 'intl-fail', realm: 'intl', tasksEnabled: true});
  const updateCardsFail = new Function(
    'window', 'document', 'ACTIVITY_TODAY',
    'function isAccountRevokedForTasks(a){ return !!(a && !a.apiKey && a.refreshRevocationConfirmed === true); }\n' +
    script.slice(taStart, taEnd) + '\n' +
    script.slice(cardActStart, cardActEnd) + '\n' +
    script.slice(cardsStart, cardsEnd) + '\nreturn updateTaskPageCheckinCards;'
  )(cardWin, cardDoc, {byUidTask: {'intl-fail\u0000checkin': {ok: false, ts: today + 'T09:00:00', message: 'boom'}}});
  updateCardsFail();
  check('国际版有失败账号时展示可点击失败胶囊',
    cardEls.intlTodayCheckinState.innerHTML.includes('dt-fail-link') &&
    cardEls.intlTodayCheckinState.innerHTML.includes('失败 1') &&
    cardEls.intlTodayCheckinPct.textContent === '50%',
    cardEls.intlTodayCheckinState.innerHTML);

  console.log('task page section assertions passed (' + checks + ' checks)');
})().catch(e => {
  console.error(e && e.stack || e);
  process.exit(1);
});

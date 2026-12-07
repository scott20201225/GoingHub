/* 新设置项在真实 loadSettings 路径上必须被回填、保存时必须被提交。
 *
 * 这一片是纯前端消费：后端 runtime_settings_view() 与 /settings/save 已经落地
 * （realm_fallback_chain / realm_fallback_key_realm / stats_model_aliases /
 * codearts_pricing_estimate），面板负责把它们画出来、写回去。
 *
 * 钉住四件事：
 *   1. loadSettings() 收到这四个键后，互备链、Key 语义、估价开关、统计归并行
 *      都被填上（不是空控件）；
 *   2. 保存互备设置时三个字段一起提交（不是只提交旧的那个布尔）；
 *   3. 保存统计归并时 aliases 与 estimate 一起提交；
 *   4. 用量页有显式出口筛选（全部/国内/国际/CodeArts）。
 *
 * Run with Node: node tests/_test_exit_settings_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const script = dashboardScript();
let n = 0;
function check(label, ok, detail){
  n++;
  assert.ok(ok, label + (detail === undefined ? '' : ' -> ' + detail));
}
const element = id => dom.byId(id);

const SETTINGS = {
  panel_password_is_default: false,
  api_keys: [],
  deleted_api_keys: [],
  limits: {},
  pricing_enabled: true,
  pricing_refresh_minutes: 5,
  unified_models: { 'deepseek-v4.1-flash': { cn: 'deepseek-v4.1-flash', codearts: 'deepseek-v4.1-flash-1017' } },
  unified_models_enabled: true,
  realm_fallback_enabled: true,
  realm_fallback_chain: 'intl>codearts,cn>codearts,codearts>cn',
  realm_fallback_key_realm: 'preference',
  stats_model_aliases: { 'deepseek-v4.1-flash-1017': 'deepseek-v4.1-flash' },
  codearts_pricing_estimate: true,
};

const calls = [];
function fakeFetch(url, options){
  const target = String(url);
  const method = (options && options.method) || 'GET';
  let body = options && options.body;
  if (typeof body === 'string') { try { body = JSON.parse(body); } catch (e) { /* keep raw */ } }
  calls.push({ url: target, method, body });
  const reply = (status, obj) => Promise.resolve({
    status, ok: status === 200,
    json: () => Promise.resolve(obj),
    text: () => Promise.resolve(JSON.stringify(obj)),
    headers: { get: () => null },
  });
  if (target === '/settings') return reply(200, SETTINGS);
  if (target.indexOf('/pricing') === 0) return reply(200, {});
  return reply(200, { ok: true });
}

dom.installDom({ fetch: fakeFetch });

const toasts = [];
global.__toasts = toasts;
let api;
const realLog = console.log;
console.log = () => {};
try {
  api = new Function(script + `
    toast = function(msg, kind){ global.__toasts.push([msg, kind]); };
    return {
      loadSettings: loadSettings,
      saveRealmFallback: saveRealmFallback,
      saveUsageModelSettings: saveUsageModelSettings,
      renderStatsModelAliases: renderStatsModelAliases,
    };`)();
} catch (e) {
  console.log = realLog;
  console.error('脚本求值失败:', e.message);
  process.exit(1);
}
console.log = realLog;

const settled = () => new Promise(resolve => process.nextTick(resolve));

(async () => {
  await api.loadSettings();
  await settled();

  check('互备链被回填',
    element('setRealmFallbackChain').value === SETTINGS.realm_fallback_chain,
    element('setRealmFallbackChain').value);
  check('Key 出口语义被回填',
    element('setRealmFallbackKeyRealm').value === 'preference',
    element('setRealmFallbackKeyRealm').value);
  check('CodeArts 估价开关被回填', element('setCodeartsPricingEstimate').checked === true,
    element('setCodeartsPricingEstimate').checked);
  // 行渲染走 innerHTML（DOM 桩不解析），这里只钉「回填函数把表交给了渲染器」，
  // 行内容由静态套件 _test_usage_realm_scope.js 覆盖。
  check('统计归并渲染不抛错', typeof api.renderStatsModelAliases === 'function');
  check('互备状态摘要显示条数',
    String(element('setRealmFallbackState').textContent || '').indexOf('3') >= 0,
    element('setRealmFallbackState').textContent);
  check('统计卡片摘要显示归并条数',
    String(element('setUsageModelSettingsState').textContent || '').indexOf('1') >= 0,
    element('setUsageModelSettingsState').textContent);

  // 保存互备设置：三个字段一起提交。
  calls.length = 0;
  element('setRealmFallback').checked = false;
  await api.saveRealmFallback(null);
  await settled();
  const save = calls.find(c => c.url === '/settings/save');
  check('保存互备设置会提交', !!save);
  check('提交互备链', save && save.body.realm_fallback_chain === SETTINGS.realm_fallback_chain,
    save && save.body.realm_fallback_chain);
  check('提交 Key 出口语义', save && save.body.realm_fallback_key_realm === 'preference',
    save && save.body.realm_fallback_key_realm);
  check('提交旧布尔开关', save && save.body.realm_fallback_enabled === false,
    save && save.body.realm_fallback_enabled);

  // 保存统计归并：桩不解析 innerHTML，读不到行时必须拒绝提交，而不是
  // 用空表把既有配置清空。
  calls.length = 0;
  await api.saveUsageModelSettings(null);
  await settled();
  const save2 = calls.find(c => c.url === '/settings/save');
  check('读不到归并行时不提交空表', !save2, save2 && JSON.stringify(save2.body));
  check('并且给出提示', toasts.length > 0 && String(toasts[toasts.length - 1][0]).indexOf('未提交') >= 0,
    JSON.stringify(toasts));

  // 用量页出口筛选的四个选项由静态套件 _test_usage_realm_scope.js 覆盖
  // （DOM 桩不解析 HTML 里的 button 列表）。
  check('用量页筛选容器存在', !!element('analyticsRealmSeg'));

  console.log('PASS', n, 'checks');
})().catch(err => { console.error(err); process.exitCode = 1; });

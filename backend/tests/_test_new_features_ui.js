/* 看板 UI 接线校验：
 *   1. accountRow() 对 nonRenewable / refreshRevoked 账号渲染「不可续期」徽章与签发主机提示；
 *      对正常 OAuth 号及静态 API Key 不误画「不可续期」，且保持单 <tr> 结构。
 *   2. 设置页 #pageSettings 包含入站 IP 黑名单（basic 组）与模型 6004 降级链（stability 组）
 *      的控件、状态徽标以及保存处理函数。
 *
 * Run with: node tests/_test_new_features_ui.js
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

const api = new Function(script + `
  return {
    accountRow: accountRow,
    saveIpBlacklist: saveIpBlacklist,
    saveModelFallback: saveModelFallback,
  };`)();

function check(label, ok, detail) {
  assert.ok(ok, label + (detail === undefined ? '' : ' -> ' + detail));
}

/* ---- 1. 账号行「不可续期」与签发主机提示 -------------------------------- */
const revokedHtml = api.accountRow({
  uid: 'acct-revoked-1',
  nickname: 'RevokedAcct',
  realm: 'intl',
  domain: 'auth.workbuddy.test',
  enabled: true,
  nonRenewable: true,
  refreshRevoked: true,
  expiresIn: '2h',
});
check('不可续期账号渲染 不可续期 徽章', revokedHtml.includes('>不可续期<'), revokedHtml);
check('不可续期悬浮提示包含 invalid_grant 说明', revokedHtml.includes('invalid_grant'), revokedHtml);
check('账号名与到期提示携带签发主机', revokedHtml.includes('签发主机：auth.workbuddy.test'), revokedHtml);
check('无冷却胶囊时保持单 <tr> 结构', (revokedHtml.match(/<tr/g) || []).length === 1, revokedHtml);

const normalHtml = api.accountRow({
  uid: 'acct-normal-1',
  nickname: 'NormalAcct',
  realm: 'intl',
  enabled: true,
  nonRenewable: false,
  expiresIn: '6d',
});
check('正常可续期账号不显示 不可续期', !normalHtml.includes('不可续期'), normalHtml);

const apiKeyHtml = api.accountRow({
  uid: 'apikey-1',
  nickname: 'KeyAcct',
  realm: 'cn',
  enabled: true,
  apiKey: true,
  nonRenewable: false,
  expiresIn: '?',
});
check('静态 API Key 不显示 不可续期', !apiKeyHtml.includes('不可续期'), apiKeyHtml);

/* ---- 2. 设置页新增配置区块与函数存在性 ---------------------------------- */
const settingsPage = html.slice(html.indexOf('<div id="pageSettings"'), html.indexOf('<div id="pageApi"'));
const sections = [...settingsPage.matchAll(/<section\b[^>]*>[\s\S]*?<\/section>/g)].map(m => m[0]);

const ipSec = sections.find(s => s.includes('id="setIpBlacklist"'));
check('设置页存在入站 IP 黑名单输入区', Boolean(ipSec));
check('入站 IP 黑名单归属于 basic 组', ipSec && ipSec.split('>')[0].includes('data-settings-group="basic"'));
check('入站 IP 黑名单绑定 saveIpBlacklist', ipSec && ipSec.includes('onclick="saveIpBlacklist(this)"'));

const fbSec = sections.find(s => s.includes('id="setModelFallbackChains"'));
check('设置页存在模型 6004 降级链输入区', Boolean(fbSec));
check('模型 6004 降级链归属于 stability 组', fbSec && fbSec.split('>')[0].includes('data-settings-group="stability"'));
check('模型 6004 降级链包含启用/自动开关与保存按钮',
  fbSec && fbSec.includes('id="setModelFallbackEnabled"')
        && fbSec.includes('id="setModelFallbackAuto"')
        && fbSec.includes('onclick="saveModelFallback(this)"'));
check('已暴露 saveIpBlacklist 与 saveModelFallback 函数',
  typeof api.saveIpBlacklist === 'function' && typeof api.saveModelFallback === 'function');

console.log('new features ui assertions passed');

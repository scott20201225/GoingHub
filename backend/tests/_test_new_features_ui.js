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
    accountIsHealthy,
    async creditsFailure(acct, response, next) {
      window.ACCOUNTS = [acct];
      CURRENT_CREDIT_DETAIL_UID = acct.uid;
      postJSON = async () => response;
      renderAccounts = () => {};
      let message;
      toast = text => { message = text; };
      const pending = reloadCreditsDetail();
      if (next) {
        window.ACCOUNTS.push(next);
        CURRENT_CREDIT_DETAIL_UID = next.uid;
      }
      await pending;
      return message;
    },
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
  lastError: 'refresh token 已被吊销 (invalid_grant)，常见原因：多端刷新',
  lastErrorDetail: 'raw-legacy-detail',
  expiresIn: '2h',
});
check('不可续期账号渲染 不可续期 徽章', revokedHtml.includes('>不可续期<'), revokedHtml);
check('不可续期悬浮提示包含 invalid_grant 说明', revokedHtml.includes('invalid_grant'), revokedHtml);
check('旧版 refreshRevoked 不能确认吊销或断言多端刷新', !/吊销|多端|raw-legacy-detail/.test(revokedHtml));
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

/* #199: 只有后端明确确认的吊销才显示专门提示，不根据失败文案或 HTTP 状态推断。 */
const oauth = {uid: 'acct-cn-1', enabled: true, realm: 'cn', expiresIn: '2h'};
const confirmed = {...oauth, nonRenewable: true, refreshRevoked: true,
  refreshRevocationConfirmed: true, lastError: 'raw-error', lastErrorDetail: 'raw-detail'};
const revokeHint = '上游已吊销此会话，请重新授权。';
for (const tokenExpired of [true, false]) {
  const row = api.accountRow({...confirmed, tokenExpired});
  check('桌面和移动端状态均显示会话吊销', row.split('>会话已吊销<').length === 3);
  check('显示重新授权提示，标准和简洁布局均提供登录按钮',
    row.includes('>' + revokeHint + '<') && row.includes('>重新登录<') && row.includes('>重登<'));
  check('吊销不展示原始响应或普通过期提示', !/raw-error|raw-detail|>凭证失效<|>可用</.test(row));
}
check('已确认吊销账号不列入可用筛选', !api.accountIsHealthy(confirmed));
check('封禁状态优先于吊销', api.accountRow({...confirmed, accountBanned: true}).includes('>账号封禁<'));
check('静态 API Key 无 OAuth 吊销提示', !api.accountRow({...confirmed, apiKey: true}).includes('吊销'));
for (const extra of [
  {expiresIn: 'expired'},
  {tokenExpired: true, lastError: 'HTTP 401'},
  {tokenExpired: true, refreshRevoked: true, nonRenewable: true, lastError: 'invalid_grant'},
  {tokenExpired: true, refreshRevocationConfirmed: 'false', lastError: 'refresh token revoked'},
]) {
  const row = api.accountRow({...oauth, ...extra});
  check('普通凭证失效不误标为会话吊销', row.includes('>凭证失效<') && !row.includes('吊销'));
}
assert.equal(window.WB_I18N.translate('会话已吊销'), 'Session revoked');
assert.equal(window.WB_I18N.translateHant('会话已吊销'), '工作階段已撤銷');
check('中英繁提示均引导重新授权', window.WB_I18N.translate(revokeHint).includes('reauthorize')
  && window.WB_I18N.translateHant(revokeHint).includes('請重新授權'));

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

(async () => {
  const other = {...oauth, uid: 'acct-cn-2'};
  assert.equal(await api.creditsFailure({...oauth}, {
    ok: false, refreshRevocationConfirmed: true, error: revokeHint,
  }, other), undefined);
  assert.equal(other.refreshRevocationConfirmed, undefined);
  const authError = {ok: false, need_relogin: true, error: 'HTTP 401 raw-detail'};
  assert.equal(await api.creditsFailure({...oauth}, {
    ok: false, refreshRevocationConfirmed: true, error: revokeHint,
  }), revokeHint);
  assert.equal(await api.creditsFailure({...confirmed}, authError), revokeHint);
  assert.equal(dom.byId('creditsModalErrorTitle').textContent, '会话已吊销');
  assert.equal(dom.byId('creditsModalErrorMsg').textContent, revokeHint);
  assert.equal(dom.byId('btnCreditsRelogin').style.display, 'inline-block');
  assert.equal(await api.creditsFailure({...oauth}, authError), '登录已过期，请重新登录');
  assert.equal(dom.byId('creditsModalErrorTitle').textContent, '登录凭证已失效');
  await api.creditsFailure({...confirmed}, {ok: false, error: 'HTTP 503'});
  assert.equal(dom.byId('creditsModalErrorTitle').textContent, '拉取积分明细失败');
  console.log('new features ui assertions passed');
})().catch(err => { console.error(err); process.exitCode = 1; });

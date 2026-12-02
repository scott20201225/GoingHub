/* 面板修改密码 & 会话校验回归：
 *
 *   1. 修改密码填写错误的当前密码返回 401 ("current password is wrong") 时，
 *      不触发 panelSessionLost() 踢下线，保留 PANEL_TOKEN 并弹出明确提示。
 *   2. 修改密码请求真正未登录返回 401 ("panel password required") 时，
 *      照常触发 panelSessionLost() 清会话并显示登录闸门。
 *   3. 后台旧 token 的在飞请求晚到返回 401 时，因 sentToken !== PANEL_TOKEN
 *      不误清已经更新的新会话令牌。
 *   4. loadKeyExtraModelCatalog() 在纯文本号池入口遇到 /v1/media/models
 *      返回 403 pool_boundary 时静默跳过，不触发 panelSessionLost()，仍返回 bge-m3。
 *
 * Run with Node: node tests/_test_panel_password_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const script = dashboardScript();

function jsonResp(status, payload) {
  return {
    status: status,
    ok: status < 400,
    json: () => Promise.resolve(payload),
    text: () => Promise.resolve(JSON.stringify(payload)),
  };
}

function boot(fetchImpl) {
  dom.installDom({fetch: fetchImpl});
  for (const id of ['setPwdCurrent', 'setPwdNew', 'setPwdState', 'panelGate', 'panelPwdInput', 'panelLoginMsg', 'toastBox']) {
    document.getElementById(id);
  }

  const realLog = console.log;
  console.log = () => {};
  const api = new Function(script + `
    const __toasts = [];
    const __origToast = toast;
    toast = function(msg, kind){
      __toasts.push({msg: msg, kind: kind});
      return __origToast(msg, kind);
    };
    let __lostCount = 0;
    const __origLost = panelSessionLost;
    panelSessionLost = function(){
      __lostCount += 1;
      return __origLost();
    };
    return {
      getJSON: getJSON,
      postJSON: postJSON,
      savePanelPassword: savePanelPassword,
      loadKeyExtraModelCatalog: loadKeyExtraModelCatalog,
      setToken: (t) => { PANEL_TOKEN = t; },
      getToken: () => PANEL_TOKEN,
      getLostCount: () => __lostCount,
      clearToasts: () => { __toasts.length = 0; },
      getToasts: () => __toasts.slice(),
      clearExtraCache: () => { window.KEY_EXTRA_MODEL_CATALOG_CACHE = {}; },
    };
  `)();
  console.log = realLog;
  return api;
}

(async function () {
  // 1. 当前密码错误：不踢出登录，提示「当前密码不正确，密码未修改」
  {
    const api = boot((url) => {
      if (url === '/panel/password') {
        return Promise.resolve(jsonResp(401, {error: {message: 'current password is wrong'}}));
      }
      return Promise.resolve(jsonResp(200, {authenticated: false}));
    });
    api.setToken('tok-active');
    dom.byId('setPwdCurrent').value = 'wrong';
    dom.byId('setPwdNew').value = 'NewPass99';
    const btn = {disabled: false};
    await api.savePanelPassword(btn);
    assert.strictEqual(btn.disabled, false);
    assert.strictEqual(api.getLostCount(), 0, '当前密码错误不应触发 panelSessionLost');
    assert.strictEqual(api.getToken(), 'tok-active', '当前密码错误不应清掉已有会话 token');
    assert.ok(api.getToasts().some(t => t.msg === '当前密码不正确，密码未修改' && t.kind === 'bad'),
      '应弹出「当前密码不正确，密码未修改」提示');
  }

  // 2. 会话真未认证返回 panel password required：仍正常清会话
  {
    const api = boot((url) => {
      if (url === '/panel/password') {
        return Promise.resolve(jsonResp(401, {error: {message: 'panel password required'}}));
      }
      return Promise.resolve(jsonResp(200, {authenticated: false}));
    });
    api.setToken('tok-expired');
    dom.byId('setPwdCurrent').value = 'admin';
    dom.byId('setPwdNew').value = 'NewPass99';
    await api.savePanelPassword({disabled: false});
    assert.strictEqual(api.getLostCount(), 1, '真未认证必须触发 panelSessionLost');
    assert.strictEqual(api.getToken(), '', '真未认证应清掉会话 token');
  }

  // 3. 旧 token 发出的在飞请求晚到返回 401，不误清已换新后的 PANEL_TOKEN
  {
    let releaseOld;
    const oldPromise = new Promise(resolve => { releaseOld = resolve; });
    const api = boot((url) => {
      if (url === '/usage?stale=1') return oldPromise;
      return Promise.resolve(jsonResp(200, {authenticated: false}));
    });
    api.setToken('tok-old');
    const inflight = api.getJSON('/usage?stale=1');
    // 请求发出后，面板已旋转/刷新到新 token
    api.setToken('tok-new');
    releaseOld(jsonResp(401, {error: {message: 'panel password required'}}));
    await assert.rejects(inflight, /unauthorized/);
    assert.strictEqual(api.getLostCount(), 0, '旧 token 401 不应误杀新会话');
    assert.strictEqual(api.getToken(), 'tok-new', '新 token 必须保持有效');
  }

  // 4. loadKeyExtraModelCatalog 遇到 403 pool_boundary 不触发 panelSessionLost，仍返回 bge-m3
  {
    const api = boot((url) => {
      if (String(url).startsWith('/v1/media/models')) {
        return Promise.resolve(jsonResp(403, {error: {message: '这个入口只服务文本模型', type: 'pool_boundary'}}));
      }
      return Promise.resolve(jsonResp(200, {authenticated: false}));
    });
    api.setToken('tok-text-pool');
    api.clearExtraCache();
    const extras = await api.loadKeyExtraModelCatalog({realm: 'intl'});
    assert.strictEqual(api.getLostCount(), 0, '纯文本入口媒体接口 403 不应踢出面板登录');
    assert.strictEqual(api.getToken(), 'tok-text-pool');
    assert.deepStrictEqual(extras.map(m => m.id), ['bge-m3']);
  }

  console.log('_test_panel_password_ui.js: all assertions passed');
})().catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});

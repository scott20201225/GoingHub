/* 外部设备令牌可视化：设置页状态卡 + 一键清推送 + 401 说明 + 账号详情弹窗自检。
 *
 * Run with Node: node tests/_test_device_token_panel_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
assert(html.includes('id="setDeviceTokenBadges"'), 'missing #setDeviceTokenBadges');
assert(html.includes('id="setDeviceTokenNotice"'), 'missing #setDeviceTokenNotice');
assert(html.includes('docs/DEVICE-TOKEN.md'), 'missing docs/DEVICE-TOKEN.md link in notice');
assert(html.includes('id="btnCopyDeviceTokenCurl"'), 'missing #btnCopyDeviceTokenCurl');
assert(html.includes('id="btnClearDeviceTokenPushes"'), 'missing #btnClearDeviceTokenPushes');
assert(html.includes('id="a2EditDeviceTokenBox"'), 'missing #a2EditDeviceTokenBox');
assert(html.includes('id="a2EditDevTokBadge"'), 'missing #a2EditDevTokBadge');
assert(html.includes('id="a2EditDevTokSummary"'), 'missing #a2EditDevTokSummary');
assert(html.includes('id="a2EditDevTokClearBtn"'), 'missing #a2EditDevTokClearBtn');
assert(html.includes('id="setSessionHeartbeatEnabled"'), 'missing #setSessionHeartbeatEnabled');
assert(html.includes('id="setSessionHeartbeatInterval"'), 'missing #setSessionHeartbeatInterval');
assert(html.includes('id="setSessionHeartbeatCnOnly"'), 'missing #setSessionHeartbeatCnOnly');
assert(html.includes('id="a2EditSessionBox"'), 'missing #a2EditSessionBox');
assert(html.includes('id="a2EditSessionBadge"'), 'missing #a2EditSessionBadge');
assert(html.includes('id="a2EditSessionProbeBtn"'), 'missing #a2EditSessionProbeBtn');
assert(html.includes('id="setDeviceTokenFeederEnabled"'), 'missing #setDeviceTokenFeederEnabled');
assert(html.includes('id="setDeviceTokenFeederInterval"'), 'missing #setDeviceTokenFeederInterval');
assert(html.includes('id="setDeviceTokenFeederTtl"'), 'missing #setDeviceTokenFeederTtl');
assert(html.includes('id="setDeviceTokenFeederSdkDir"'), 'missing #setDeviceTokenFeederSdkDir');
assert(html.includes('id="btnDetectLocalSdk"'), 'missing #btnDetectLocalSdk');
assert(html.includes('id="btnRefreshLocalSdk"'), 'missing #btnRefreshLocalSdk');
assert(html.includes('id="btnSaveLocalFeeder"'), 'missing #btnSaveLocalFeeder');
assert(html.includes('id="cnClientPlatformBar"'), 'missing #cnClientPlatformBar');
assert(html.includes('id="btnCnPlatformDefault"'), 'missing #btnCnPlatformDefault');
assert(html.includes('id="btnCnPlatformLegacy279"'), 'missing #btnCnPlatformLegacy279');
assert(html.includes('id="btnCnPlatformLinux"'), 'missing #btnCnPlatformLinux');
assert(html.includes('id="setCnClientPlatformState"'), 'missing #setCnClientPlatformState');

const script = dashboardScript();
const calls = [];
const copied = [];
const toasts = [];
let confirmResult = true;

dom.installDom({
  confirm: () => confirmResult,
  fetch: (url, opts) => {
    const target = String(url);
    const method = (opts && opts.method) || 'GET';
    calls.push({url: target, method});
    if (target === '/settings/device-token?all=1' && method === 'DELETE') {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          device_token_status: {
            source: 'none', mode: 'none', configured_file: '', loaded: false,
            ready: false, stale: false, length: 0, token_prefix: '',
            updated_at: 0, expires_at: 0, pushed_accounts: 0, intl_enabled: false, cached_at: 0,
          },
        }),
      });
    }
    if (target === '/settings/device-token/accounts/acct-1' && method === 'GET') {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          uid: 'acct-1', realm: 'cn', product: 'workbuddy',
          allowed: true, blocked_reason: '', effective_source: 'account_push',
          ready: true, stale: false, length: 1222, token_prefix: 'v3:abc...',
          updated_at: 1760000000, expires_at: 1760000600,
          has_account_push: true, has_account_saved: false,
          hint: '命中按号 HTTP 推送（1222 字节）',
        }),
      });
    }
    if (target === '/settings/device-token/accounts/acct-1' && method === 'DELETE') {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          device_token_status: {
            source: 'none', mode: 'none', configured_file: '', loaded: false,
            ready: false, stale: false, length: 0, token_prefix: '',
            updated_at: 0, expires_at: 0, pushed_accounts: 0, intl_enabled: false, cached_at: 0,
          },
        }),
      });
    }
    if (target === '/settings/device-token/feeder/detect' && method === 'POST') {
      const body = {
        ok: true,
        device_token_feeder: {
          enabled: false, interval_seconds: 240, ttl_seconds: 900, sdk_dir: '',
          found: true, detected_app_version: '5.13.2', detected_variant: 'domestic',
          detected_runtime_kind: 'electron', state: 'disabled', last_ok_at: 0,
          last_length: 0, last_prefix: '', last_error: '', reason: '',
        },
      };
      return Promise.resolve({ ok: true, status: 200, text: async () => JSON.stringify(body), json: async () => body });
    }
    if (target === '/settings/device-token/feeder/refresh' && method === 'POST') {
      const body = {
        ok: true,
        error: '',
        device_token_feeder: {
          enabled: false, interval_seconds: 240, ttl_seconds: 900, sdk_dir: '',
          found: true, detected_app_version: '5.13.2', detected_variant: 'domestic',
          detected_runtime_kind: 'electron', state: 'ok', last_ok_at: 1760000100,
          last_length: 1274, last_prefix: 'v3:AAA...', last_error: '', reason: '',
        },
        device_token_status: {
          source: 'push', mode: 'push', configured_file: '', loaded: true,
          ready: true, stale: false, length: 1274, token_prefix: 'v3:AAA...',
          updated_at: 1760000100, expires_at: 1760001000, pushed_accounts: 0, intl_enabled: false, cached_at: 1760000100,
        },
      };
      return Promise.resolve({ ok: true, status: 200, text: async () => JSON.stringify(body), json: async () => body });
    }
    if (target === '/settings/save' && method === 'POST') {
      let reqPayload = {};
      try { reqPayload = JSON.parse((opts && opts.body) || '{}'); } catch (_) {}
      const reqPlatform = (reqPayload.upstream && typeof reqPayload.upstream.client_platform === 'string')
        ? reqPayload.upstream.client_platform : '';
      const body = {
        ok: true,
        upstream: { client_platform: reqPlatform },
        device_token_feeder: {
          enabled: true, interval_seconds: 180, ttl_seconds: 600, sdk_dir: '',
          found: true, detected_app_version: '5.13.2', detected_variant: 'domestic',
          detected_runtime_kind: 'electron', state: 'ok', last_ok_at: 1760000100,
          last_length: 1274, last_prefix: 'v3:AAA...', last_error: '', reason: '',
        },
        device_token_status: {
          source: 'push', mode: 'push', configured_file: '', loaded: true,
          ready: true, stale: false, length: 1274, token_prefix: 'v3:AAA...',
          updated_at: 1760000100, expires_at: 1760001000, pushed_accounts: 0, intl_enabled: false, cached_at: 1760000100,
        },
      };
      return Promise.resolve({ ok: true, status: 200, text: async () => JSON.stringify(body), json: async () => body });
    }
    return Promise.resolve({ok: true, status: 200, json: async () => ({})});
  },
});

global.location = {origin: 'http://127.0.0.1:8788'};
global.navigator = {clipboard: {writeText: async v => { copied.push(String(v)); }}};

const api = new Function(script + `
  toast = function(msg, kind){ global.__dtToasts.push([msg, kind]); };
  window.toast = toast;
  window.authHeaders = function(){ return {'X-Panel-Token': 'sess-ok'}; };
  return {
    applyDeviceTokenStatus: applyDeviceTokenStatus,
    copyDeviceTokenCurl: copyDeviceTokenCurl,
    clearAllDeviceTokenPushes: clearAllDeviceTokenPushes,
    a2RenderAccountDeviceToken: window.a2RenderAccountDeviceToken,
    a2CheckAccountDeviceToken: window.a2CheckAccountDeviceToken,
    a2CopyAccountDeviceTokenCurl: window.a2CopyAccountDeviceTokenCurl,
    a2ClearAccountDeviceToken: window.a2ClearAccountDeviceToken,
    a2RenderAccountSessionLifecycle: window.a2RenderAccountSessionLifecycle,
    a2ProbeAccountSession: window.a2ProbeAccountSession,
    applyDeviceTokenFeeder: applyDeviceTokenFeeder,
    detectLocalDeviceTokenSdk: detectLocalDeviceTokenSdk,
    refreshLocalDeviceTokenFeeder: refreshLocalDeviceTokenFeeder,
    saveDeviceTokenFeeder: saveDeviceTokenFeeder,
    applyCnClientPlatform: applyCnClientPlatform,
    setCnClientPlatform: setCnClientPlatform,
  };
`)();
global.__dtToasts = toasts;

const byId = id => dom.byId(id);

(async () => {
  // 1. Settings badges & clear button visibility for push mode
  api.applyDeviceTokenStatus({
    source: 'push', mode: 'push', configured_file: '', loaded: true,
    ready: true, stale: false, length: 1222, token_prefix: 'v3:abc...',
    updated_at: 1760000000, expires_at: 1760000600, pushed_accounts: 2,
    intl_enabled: false, cached_at: 1760000000,
  });
  assert(byId('setDeviceTokenBadges').innerHTML.includes('已就绪'));
  assert(byId('setDeviceTokenBadges').innerHTML.includes('HTTP 推送'));
  assert(byId('setDeviceTokenBadges').innerHTML.includes('v3:abc... (1222B)'));
  assert(byId('setDeviceTokenBadges').innerHTML.includes('按号推送：2'));
  assert(byId('setDeviceTokenBadges').innerHTML.includes('国际版：默认关闭'));
  assert.strictEqual(byId('btnClearDeviceTokenPushes').hidden, false);

  // 2. Copy placeholder curl (never real secret)
  await api.copyDeviceTokenCurl();
  assert.strictEqual(copied.length, 1);
  assert(copied[0].includes('/settings/device-token'));
  assert(copied[0].includes('<API_KEY>'));
  assert(!copied[0].includes('sess-ok'));

  // 3. Clear all pushes calls DELETE /settings/device-token?all=1 and hides clear btn
  await api.clearAllDeviceTokenPushes({});
  assert(calls.some(c => c.method === 'DELETE' && c.url === '/settings/device-token?all=1'));
  assert.strictEqual(byId('btnClearDeviceTokenPushes').hidden, true);

  // 4. Account detail rendering across states
  api.a2RenderAccountDeviceToken({
    allowed: true, blocked_reason: '', effective_source: 'none',
    ready: false, stale: false, length: 0, token_prefix: '', expires_at: 0,
    has_account_push: false, hint: 'CLI 2.192.0 起发送 X-Device-Token',
  });
  assert.strictEqual(byId('a2EditDevTokBadge').textContent, '未配置');
  assert(byId('a2EditDevTokSummary').textContent.includes('CLI 2.192.0'));
  assert.strictEqual(byId('a2EditDevTokClearBtn').hidden, true);

  api.a2RenderAccountDeviceToken({
    allowed: false, blocked_reason: 'intl_disabled', effective_source: 'none',
    ready: false, stale: false, length: 0, token_prefix: '', expires_at: 0,
    has_account_push: false, hint: '国际版默认关闭',
  });
  assert.strictEqual(byId('a2EditDevTokBadge').textContent, '国际版默认关');

  api.a2RenderAccountDeviceToken({
    allowed: true, blocked_reason: '', effective_source: 'directory',
    ready: false, stale: false, length: 0, token_prefix: '', expires_at: 0,
    has_account_push: false, hint: '未找到文件',
  });
  assert.strictEqual(byId('a2EditDevTokBadge').textContent, '未就绪');
  assert(byId('a2EditDevTokSummary').textContent.includes('按号目录'));

  // 5. Account detail check, copy curl, and clear per-account push
  document.getElementById('a2EditUid').value = 'acct-1';
  await api.a2CheckAccountDeviceToken('acct-1');
  assert.strictEqual(byId('a2EditDevTokBadge').textContent, '已就绪');
  assert(byId('a2EditDevTokSummary').textContent.includes('v3:abc... (1222B)'));
  assert.strictEqual(byId('a2EditDevTokClearBtn').hidden, false);

  await api.a2CopyAccountDeviceTokenCurl();
  assert(copied[1].includes('/settings/device-token/accounts/acct-1'));
  assert(copied[1].includes('<API_KEY>'));

  await api.a2ClearAccountDeviceToken({});
  assert(calls.some(c => c.method === 'DELETE' && c.url === '/settings/device-token/accounts/acct-1'));

  // 6. Session lifecycle rendering & probe
  api.a2RenderAccountSessionLifecycle({
    state: 'active', reported: true, lastHeartbeatAt: 1760000000,
    nextHeartbeatAt: 1760000300, lastProbeDetail: '会话正常',
  });
  assert.strictEqual(byId('a2EditSessionBadge').textContent, '活跃');
  assert(byId('a2EditSessionSummary').textContent.includes('已上报会话'));
  api.a2RenderAccountSessionLifecycle({
    state: 'revoked', reported: true, lastProbeDetail: 'HTTP 401：会话已失效',
  });
  assert.strictEqual(byId('a2EditSessionBadge').textContent, '已吊销');

  // 7. Windows local official turing-sdk auto-feeder card
  api.applyDeviceTokenFeeder({
    enabled: false, interval_seconds: 240, ttl_seconds: 900, sdk_dir: '',
    found: true, detected_app_version: '5.13.2', detected_variant: 'domestic',
    detected_runtime_kind: 'electron', state: 'disabled', last_ok_at: 0,
    last_length: 0, last_prefix: '', last_error: '', reason: '',
  });
  assert.strictEqual(byId('setDeviceTokenFeederEnabled').checked, false);
  assert.strictEqual(byId('setDeviceTokenFeederState').textContent, '(默认关闭)');
  assert(byId('setDeviceTokenFeederMeta').textContent.includes('WorkBuddy 5.13.2'));
  assert(byId('setDeviceTokenFeederMeta').textContent.includes('domestic'));
  assert(byId('setDeviceTokenFeederMeta').textContent.includes('Electron Node'));

  await api.detectLocalDeviceTokenSdk({});
  assert(calls.some(c => c.method === 'POST' && c.url === '/settings/device-token/feeder/detect'));

  await api.refreshLocalDeviceTokenFeeder({});
  assert(calls.some(c => c.method === 'POST' && c.url === '/settings/device-token/feeder/refresh'));
  assert(byId('setDeviceTokenFeederMeta').textContent.includes('1274B'));
  assert(byId('setDeviceTokenBadges').innerHTML.includes('v3:AAA... (1274B)'));

  byId('setDeviceTokenFeederEnabled').checked = true;
  byId('setDeviceTokenFeederInterval').value = '180';
  byId('setDeviceTokenFeederTtl').value = '600';
  await api.saveDeviceTokenFeeder({});
  assert(calls.some(c => c.method === 'POST' && c.url === '/settings/save'));
  assert(byId('setDeviceTokenFeederState').textContent.includes('已启用'));

  // 8. Experimental CN Linux 5.11.8 client platform toggle buttons
  api.applyCnClientPlatform('');
  assert.strictEqual(byId('setCnClientPlatformState').textContent, '(默认 Windows)');
  assert.strictEqual(byId('btnCnPlatformDefault').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(byId('btnCnPlatformLinux').getAttribute('aria-pressed'), 'false');

  await api.setCnClientPlatform('legacy_279', byId('btnCnPlatformLegacy279'));
  assert.strictEqual(byId('setCnClientPlatformState').textContent, '(v2.7.9 经典 · 5.11.3)');
  assert.strictEqual(byId('btnCnPlatformDefault').getAttribute('aria-pressed'), 'false');
  assert.strictEqual(byId('btnCnPlatformLegacy279').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(byId('btnCnPlatformLinux').getAttribute('aria-pressed'), 'false');

  await api.setCnClientPlatform('linux', byId('btnCnPlatformLinux'));
  assert.strictEqual(byId('setCnClientPlatformState').textContent, '(实验性 · Linux 5.11.8)');
  assert.strictEqual(byId('btnCnPlatformDefault').getAttribute('aria-pressed'), 'false');
  assert.strictEqual(byId('btnCnPlatformLegacy279').getAttribute('aria-pressed'), 'false');
  assert.strictEqual(byId('btnCnPlatformLinux').getAttribute('aria-pressed'), 'true');

  await api.setCnClientPlatform('', byId('btnCnPlatformDefault'));
  assert.strictEqual(byId('setCnClientPlatformState').textContent, '(默认 Windows)');
  assert.strictEqual(byId('btnCnPlatformDefault').getAttribute('aria-pressed'), 'true');
  assert.strictEqual(byId('btnCnPlatformLegacy279').getAttribute('aria-pressed'), 'false');

  console.log('device token panel UI assertions passed (54 checks)');
})().catch(err => {
  console.error(err);
  process.exit(1);
});

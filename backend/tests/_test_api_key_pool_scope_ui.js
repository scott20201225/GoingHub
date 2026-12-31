/* UI contract tests for 3-tier API Key pool_scope selector & badges.
 * Run with Node: node tests/_test_api_key_pool_scope_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

const posted = [];
const toasts = [];

dom.installDom({
  fetch: (url, init) => {
    const body = init && init.body ? JSON.parse(init.body) : null;
    if (init && init.method === 'POST') posted.push({url: String(url), body});
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve({ok: true}),
      text: () => Promise.resolve('{"ok":true}'),
    });
  },
});

const api = new Function(script + `
  toast = function(msg, kind){ global.__toasts.push([msg, kind]); };
  loadSettings = async function(){};
  return {
    getRows: () => API_KEY_ROWS,
    setRows: rows => { API_KEY_ROWS = rows; },
    onKeyPoolScopeChange,
    saveSingleKey,
    renderKeyRows,
    translate: s => window.WB_I18N.translate(s),
    translateHant: s => window.WB_I18N.translateHant(s),
  };
`)();
global.__toasts = toasts;

(async () => {
  // 1. Source contains pool_scope UI selector, badge, and save wiring.
  assert.ok(html.includes('id="editKeyPoolScope_'), 'missing editKeyPoolScope select');
  assert.ok(html.includes('仅对话模型（默认）'), 'missing default option');
  assert.ok(html.includes('仅媒体号池（/v1/models 输出媒体模型）'), 'missing media option');
  assert.ok(html.includes('全部模型（对话 + 媒体）'), 'missing all option');
  assert.ok(html.includes('pool_scope: row.pool_scope || \'\''), 'saveApiKeys missing pool_scope');

  // 2. onKeyPoolScopeChange disables codearts/raccoon & forces realm to cn on media mode.
  const scopeEl = dom.makeElement('select', {permissive: true});
  const realmState = {value: 'codearts'};
  const fakeOptions = [
    {value: '', disabled: false},
    {value: 'cn', disabled: false},
    {value: 'intl', disabled: false},
    {value: 'codearts', disabled: false},
    {value: 'raccoon', disabled: false},
  ];
  const realmEl = {options: fakeOptions, get value(){ return realmState.value; }, set value(v){ realmState.value = v; }};
  const hintEl = dom.makeElement('div', {permissive: true});
  const nameEl = dom.makeElement('input', {permissive: true});
  const keyValEl = dom.makeElement('input', {permissive: true});
  const elements = {
    editKeyPoolScope_0: scopeEl,
    editKeyRealm_0: realmEl,
    editKeyPoolScopeHint_0: hintEl,
    editKeyName_0: nameEl,
    editKeyValue_0: keyValEl,
  };
  const origGet = document.getElementById;
  document.getElementById = id => elements[id] || (origGet ? origGet.call(document, id) : null);

  scopeEl.value = 'media';
  realmEl.value = 'codearts';
  api.onKeyPoolScopeChange(0);
  assert.strictEqual(realmEl.value, 'cn');
  assert.strictEqual(fakeOptions[3].disabled, true);
  assert.strictEqual(fakeOptions[4].disabled, true);
  assert.ok(hintEl.textContent.includes('仅输出该出口的媒体模型'));

  scopeEl.value = 'all';
  api.onKeyPoolScopeChange(0);
  assert.strictEqual(fakeOptions[3].disabled, false);
  assert.ok(hintEl.textContent.includes('无限画布'));

  // 3. saveSingleKey posts pool_scope cleanly.
  api.setRows([{
    id: 'k1', name: 'Canvas', key: 'sk-canvas-1234', masked: '',
    realm: 'cn', pool_scope: '', models: [], accounts: [],
    concurrency_limit: 0, daily_token_limit: 0, credit_limit: 0, credit_used: 0,
    enabled: true, _editing: true,
  }]);
  nameEl.value = 'Canvas';
  realmEl.value = 'cn';
  scopeEl.value = 'media';
  keyValEl.value = 'sk-canvas-1234';
  await api.saveSingleKey(0, null);
  document.getElementById = origGet;
  assert.strictEqual(posted.length, 1);
  assert.strictEqual(posted[0].url, '/settings/save');
  assert.strictEqual(posted[0].body.api_keys[0].pool_scope, 'media');

  // 4. EN & zh-Hant translations exist.
  assert.strictEqual(api.translate('号池与模型范围'), 'Pool & model scope');
  assert.strictEqual(api.translate('对话+媒体'), 'Chat + Media');
  assert.strictEqual(api.translateHant('号池与模型范围'), '號池與模型範圍');

  console.log('api key pool scope UI assertions passed');
})().catch(err => { console.error(err); process.exit(1); });

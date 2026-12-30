/* UI contract tests for per-channel Slow Mode settings card.
 * Run with Node: node tests/_test_slow_mode_ui.js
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
    if(init && init.method === 'POST') posted.push({url: String(url), body});
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve({ok: true}),
      text: () => Promise.resolve('{"ok":true}'),
    });
  },
});

const api = new Function(script + `
  toast = function(msg, kind){ global.__toasts.push([msg, kind]); };
  loadSettings = function(){};
  return {
    applySlowModeSettings,
    onSlowModeToggle,
    saveSlowMode,
    translate: s => window.WB_I18N.translate(s),
    translateHant: s => window.WB_I18N.translateHant(s),
  };
`)();
global.__toasts = toasts;

(async () => {
  // 1. HTML contains expected Slow Mode controls.
  ['setSlowModeEnabled', 'setSlowModeRealmCn', 'setSlowModeRealmIntl',
   'setSlowModeRealmCodearts', 'setSlowModeRealmRaccoon',
   'setSlowModeMaxConcurrent', 'setSlowModeSingleConn',
   'setSlowModePreferExpiring',
   'setSlowModeState', 'setSlowModeLocked'].forEach(id => {
    assert.ok(html.includes('id="' + id + '"'), 'missing DOM id: ' + id);
  });
  assert.ok(/<input[^>]*id="setSlowModeMaxConcurrent"[^>]*type="number"/.test(html),
    'setSlowModeMaxConcurrent should be a number input');

  // 2. applySlowModeSettings populates state & locked account display.
  api.applySlowModeSettings(
    {enabled: true, realms: ['cn', 'raccoon'], max_concurrent: 5, single_connection: true, prefer_expiring: true},
    {cn: 'acct1234', raccoon: 'racc5678'},
  );
  assert.strictEqual(dom.byId('setSlowModeEnabled').checked, true);
  assert.strictEqual(dom.byId('setSlowModeRealmCn').checked, true);
  assert.strictEqual(dom.byId('setSlowModeRealmIntl').checked, false);
  assert.strictEqual(dom.byId('setSlowModeRealmRaccoon').checked, true);
  assert.strictEqual(dom.byId('setSlowModeMaxConcurrent').value, '5');
  assert.strictEqual(dom.byId('setSlowModeSingleConn').checked, true);
  assert.strictEqual(dom.byId('setSlowModePreferExpiring').checked, true);
  assert.ok(dom.byId('setSlowModeState').textContent.includes('cn/raccoon'));
  assert.ok(dom.byId('setSlowModeState').textContent.includes('并发≤5'));
  assert.ok(dom.byId('setSlowModeState').textContent.includes('临期优先'));
  assert.ok(dom.byId('setSlowModeLocked').textContent.includes('cn:acct1234'));

  // 3. Enabling with no channels selected auto-checks CN.
  api.applySlowModeSettings({enabled: false, realms: [], max_concurrent: 1, single_connection: true}, {});
  api.onSlowModeToggle(true);
  assert.strictEqual(dom.byId('setSlowModeRealmCn').checked, true);

  // 4. Save blocks when enabled with zero channels selected.
  dom.byId('setSlowModeEnabled').checked = true;
  dom.byId('setSlowModeRealmCn').checked = false;
  await api.saveSlowMode(null);
  assert.strictEqual(posted.length, 0);
  assert.ok(toasts.some(([, k]) => k === 'warn'));

  // 4b. Save blocks invalid max_concurrent values.
  dom.byId('setSlowModeRealmCn').checked = true;
  for (const bad of ['0', '101', '2.5', '']) {
    toasts.length = 0;
    dom.byId('setSlowModeMaxConcurrent').value = bad;
    await api.saveSlowMode(null);
    assert.strictEqual(posted.length, 0, 'should reject bad max_concurrent: ' + bad);
    assert.ok(toasts.some(([, k]) => k === 'warn'), 'should warn for bad max_concurrent: ' + bad);
  }

  // 5. Save sends normalized payload with custom max_concurrent.
  dom.byId('setSlowModeRealmCn').checked = true;
  dom.byId('setSlowModeRealmCodearts').checked = true;
  dom.byId('setSlowModeMaxConcurrent').value = '6';
  dom.byId('setSlowModeSingleConn').checked = true;
  dom.byId('setSlowModePreferExpiring').checked = true;
  await api.saveSlowMode(null);
  assert.strictEqual(posted.length, 1);
  assert.strictEqual(posted[0].url, '/settings/save');
  assert.deepStrictEqual(posted[0].body, {
    slow_mode: {
      enabled: true,
      realms: ['cn', 'codearts'],
      max_concurrent: 6,
      single_connection: true,
      prefer_expiring: true,
    },
  });

  // 6. EN & zh-Hant translations exist.
  assert.strictEqual(api.translate('慢速模式'), 'Slow Mode');
  assert.strictEqual(api.translate('启用慢速模式'), 'Enable Slow Mode');
  assert.strictEqual(api.translateHant('慢速模式'), '慢速模式');
  assert.strictEqual(api.translateHant('启用慢速模式'), '啟用慢速模式');

  console.log('slow mode UI assertions passed');
})().catch(err => { console.error(err); process.exit(1); });

/* 上游正文响应超时：设置卡片与保存入口必须存在，且 policy_pending 时提示告警。 */
'use strict';
const assert = require('assert');
const vm = require('vm');
const html = require('./_dashboard_source.js').dashboardHtml();
const script = html;
for(const id of ['setBodyTimeout','setBodyTimeoutLow','setBodyTimeoutMedium',
                 'setBodyTimeoutHigh','setBodyTimeoutMax','setBodyTimeoutModels',
                 'setBodyTimeoutCross']){
  assert.ok(html.includes('id="' + id + '"'), '缺少 #' + id);
}
assert.ok(html.includes('上游正文响应超时'));
assert.ok(/onclick="saveBodyTimeout\(this\)"/.test(html));
assert.ok(html.includes('body_timeout_by_model_effort'));
assert.ok(html.includes('body_timeout_by_effort'));

// Extract top-level functions (closed by a brace at column 0) and execute in vm.
function extractFn(src, signature){
  const start = src.indexOf(signature);
  assert.ok(start >= 0, 'missing ' + signature);
  const end = src.indexOf('\n}\n', start);
  assert.ok(end > start, 'end not found for ' + signature);
  return src.slice(start, end + 3);
}
const funcsSrc = [
  extractFn(html, 'function parseBodyTimeoutLines('),
  extractFn(html, 'async function saveBodyTimeout('),
  extractFn(html, 'async function saveRaccoonSettings('),
  extractFn(html, 'async function saveGlobalPrompt('),
  extractFn(html, 'async function saveModelFallback('),
].join('\n');

function makeHarness(serverReply, values){
  const toasts = [];
  const els = Object.assign({}, values || {});
  const ctx = {
    console, Number, String, parseInt, parseFloat, Math, Array, Object, JSON, Promise,
    window: {updateUI(){}},
    document: {getElementById(id){
      if(!(id in els)) els[id] = {value: '30', checked: false};
      return els[id];
    }},
    toast(msg, kind){ toasts.push({msg, kind}); },
    async postJSON(){ return serverReply; },
    async loadSettings(){},
    async refreshActiveRealm(){},
    renderRaccoonSettings(){},
    updateUI(){},
  };
  vm.createContext(ctx);
  vm.runInContext(funcsSrc, ctx);
  return {ctx, toasts};
}

(async () => {
  // 1) body timeout: policy_pending=true must warn, not green success
  let h = makeHarness({policy_pending: true}, {
    setBodyTimeout: {value: '300'}, setBodyTimeoutModels: {value: 'GLM-5.4=600'},
    setBodyTimeoutCross: {value: ''}, setBodyTimeoutLow: {value: ''},
    setBodyTimeoutMedium: {value: ''}, setBodyTimeoutHigh: {value: ''}, setBodyTimeoutMax: {value: ''},
  });
  await h.ctx.saveBodyTimeout(null);
  assert.strictEqual(h.toasts.length, 1);
  assert.strictEqual(h.toasts[0].kind, 'warn', 'policy_pending should warn for saveBodyTimeout');

  // 2) body timeout normal reply still shows ok
  h = makeHarness({ok: true}, {
    setBodyTimeout: {value: '300'}, setBodyTimeoutModels: {value: ''},
    setBodyTimeoutCross: {value: ''}, setBodyTimeoutLow: {value: ''},
    setBodyTimeoutMedium: {value: ''}, setBodyTimeoutHigh: {value: ''}, setBodyTimeoutMax: {value: ''},
  });
  await h.ctx.saveBodyTimeout(null);
  assert.strictEqual(h.toasts[h.toasts.length - 1].kind, 'ok', 'normal reply should stay ok for saveBodyTimeout');

  // 3) saveGlobalPrompt & saveModelFallback policy_pending warn
  h = makeHarness({policy_pending: true}, {
    setGlobalPromptMode: {value: 'append'}, setGlobalPromptText: {value: 'x'},
    setModelFallbackEnabled: {checked: true}, setModelFallbackAuto: {checked: false},
    setModelFallbackChains: {value: 'glm-5.3 = glm-5.4'},
  });
  await h.ctx.saveGlobalPrompt(null);
  assert.strictEqual(h.toasts[0].kind, 'warn', 'policy_pending should warn for saveGlobalPrompt');
  await h.ctx.saveModelFallback(null);
  assert.strictEqual(h.toasts[1].kind, 'warn', 'policy_pending should warn for saveModelFallback');

  // 4) Raccoon policy_pending warn (supply minimal required DOM values via defaults stubbed in function)
  const raccoonVals = {};
  h = makeHarness({policy_pending: true, raccoon: {enabled: false}}, raccoonVals);
  // Ensure function defaults handle empty strings/ids safely:
  await h.ctx.saveRaccoonSettings(null);
  assert.strictEqual(h.toasts[0].kind, 'warn', 'policy_pending should warn for saveRaccoonSettings');

  console.log('body timeout UI + policy_pending assertions passed');
})().catch(err => { console.error(err); process.exit(1); });

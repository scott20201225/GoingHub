/* Settings decorator idempotency (#157) & recent usage reload on realm switch (#136).
 *
 * Run with Node:
 *   node tests/_test_settings_no_flicker.js
 */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');

const html = dashboardHtml();
const script = dashboardScript();
const kernelJs = fs.readFileSync(path.join(__dirname, '..', 'frontend', 'web', 'kernel.js'), 'utf8');
let checks = 0;

function check(label, ok, detail){
  assert.ok(ok, label + (detail === undefined ? '' : '  [' + detail + ']'));
  checks += 1;
}

// 1. agent_d pauses MutationObserver during refresh and uses idempotent DOM setters.
const agentDStart = script.indexOf('/* --- agent_d --- */');
const agentDBodyStart = script.indexOf('var GROUPS = {', agentDStart);
const agentDEnd = script.indexOf('window.NEXT_SETTINGS_GROUPS = GROUPS;', agentDBodyStart);
assert.ok(agentDStart >= 0 && agentDBodyStart > agentDStart && agentDEnd > agentDBodyStart, 'cannot locate agent_d block');
const agentDSrc = script.slice(agentDBodyStart, agentDEnd);

check('refresh disconnects observer before mutating DOM and reconnects in finally',
  /if\(observer\)\s*observer\.disconnect\(\)/.test(agentDSrc) &&
  /startObservingSettings\(\)/.test(agentDSrc) &&
  /takeRecords\(\)/.test(agentDSrc));
check('agent_d uses idempotent class/attr/text helpers',
  agentDSrc.includes('function addClassOnce(') &&
  agentDSrc.includes('function setTextOnce(') &&
  /if\(sections\[i\]\.hidden !== nextHidden\) sections\[i\]\.hidden = nextHidden/.test(agentDSrc));

// 2. Runtime behavior simulation for idempotent refresh + observer pause.
let disconnectCalls = 0;
let observeCalls = 0;
let textWriteCount = 0;
let attrWriteCount = 0;

function makeEl(tag, initial){
  let text = initial && initial.text || '';
  const attrs = Object.assign({}, initial && initial.attrs || {});
  const clsSet = new Set((initial && initial.classes) || []);
  const el = {
    tagName: tag,
    hidden: false,
    children: [],
    style: {},
    parentElement: null,
    classList: {
      contains: c => clsSet.has(c),
      add: c => { clsSet.add(c); },
      remove: c => { clsSet.delete(c); },
    },
    getAttribute: k => (k in attrs ? attrs[k] : null),
    setAttribute: (k, v) => { attrWriteCount++; attrs[k] = String(v); },
    hasAttribute: k => k in attrs,
    removeAttribute: k => { attrWriteCount++; delete attrs[k]; },
    get textContent(){ return text; },
    set textContent(v){ textWriteCount++; text = String(v); },
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    appendChild: c => { c.parentElement = el; el.children.push(c); return c; },
    matches: () => false,
    addEventListener: () => {},
  };
  return el;
}

const titleEl = makeEl('H2', {text: '基础与认证'});
const descEl = makeEl('P', {text: '网关全局参数、访问密码与面板外观。'});
const countEl = makeEl('SPAN', {text: '1', classes: ['next-settings-group-count']});
const labelEl = makeEl('SPAN', {text: '常规与安全', classes: ['next-settings-group-label']});
const btnEl = makeEl('BUTTON', {attrs: {'data-settings-group': 'basic', 'aria-pressed': 'true'}, classes: ['next-settings-group', 'active']});
btnEl.querySelector = sel => sel === '.next-settings-group-count' ? countEl : (sel === '.next-settings-group-label' ? labelEl : null);
const secEl = makeEl('SECTION', {attrs: {'data-settings-group': 'basic', 'data-setting-compact': '1'}, classes: ['next-setting-compact']});
secEl.querySelector = sel => sel === 'h2' ? makeEl('H2', {classes: ['next-setting-compact-title']}) : null;

class FakeObserver {
  observe(){ observeCalls++; }
  disconnect(){ disconnectCalls++; }
  takeRecords(){ return []; }
}

const fakeShell = makeEl('DIV', {classes: ['next-settings-shell']});
const fakeContent = makeEl('DIV', {attrs: {id: 'nextSettingsContent'}});
const fakeSearch = makeEl('INPUT', {attrs: {id: 'settingsSearch'}});
const fakeResults = makeEl('DIV', {attrs: {id: 'settingsSearchResults'}});
fakeShell.querySelector = sel => sel === '#nextSettingsContent' ? fakeContent : null;
const fakePage = makeEl('DIV', {attrs: {id: 'pageSettings'}});
fakePage.querySelector = sel => sel === '.next-settings-shell' ? fakeShell
  : (sel === '#settingsSearch' ? fakeSearch : (sel === '#settingsSearchResults' ? fakeResults : null));
fakePage.querySelectorAll = sel => {
  if(sel === '#nextSettingsContent > section' || sel === 'section[data-settings-group]') return [secEl];
  return [];
};

const fakeDoc = {
  getElementById: id => id === 'pageSettings' ? fakePage
    : (id === 'nextSettingsTitle' ? titleEl : (id === 'nextSettingsDesc' ? descEl : null)),
  querySelector: () => null,
  querySelectorAll: sel => sel === '#nextSettingsGroups .next-settings-group' ? [btnEl] : [],
};
const fakeWin = {
  location: {search: ''},
  setTimeout: () => 1,
};

const api = new Function('window', 'document', 'MutationObserver', 'localStorage', 'ROOT',
  agentDSrc + '\nreturn {nextInitD, refresh};'
)(fakeWin, fakeDoc, FakeObserver, {getItem: () => null}, makeEl('HTML'));

// Check source does not contain unguarded count.textContent =
check('updateCounts uses setTextOnce rather than raw textContent=',
  !agentDSrc.includes('count.textContent ='));

// Run nextInitD + repeat refresh and verify observer pauses + 0 redundant text/attr writes on repeat.
api.nextInitD();
const textAfterInit = textWriteCount;
const attrAfterInit = attrWriteCount;
api.refresh();
api.refresh();
check('refresh disconnects and reconnects observer cleanly on each call',
  disconnectCalls === 2 && observeCalls === 3,
  `disconnect=${disconnectCalls} observe=${observeCalls}`);
check('repeat refresh emits zero redundant textContent or attribute writes',
  textWriteCount === textAfterInit && attrWriteCount === attrAfterInit,
  `text: ${textAfterInit}->${textWriteCount}, attr: ${attrAfterInit}->${attrWriteCount}`);

// 3. kernel.js wake only refreshes when visible state transitions false -> true.
check('kernel.js tracks wasVisible before calling refresh on MutationObserver wake',
  /let wasVisible\s*=\s*false/.test(kernelJs) && /if\(!wasVisible\)/.test(kernelJs));

// 4. switchViewRealm uses wbaReloadUsage rather than throttled loadAnalytics (#136).
const swStart = script.indexOf('async function switchViewRealm(');
const swEnd = script.indexOf('function realmLabel(', swStart);
assert.ok(swStart >= 0 && swEnd > swStart, 'cannot locate switchViewRealm');
const swSrc = script.slice(swStart, swEnd);
check('switchViewRealm reloads usage/recent list via wbaReloadUsage',
  swSrc.includes('wbaReloadUsage') && !/\bloadAnalytics\(\)\s*[,)]/.test(swSrc.replace(/:\s*loadAnalytics\(\)/g, '')));

console.log('settings no-flicker & recent reload assertions passed (' + checks + ' checks)');

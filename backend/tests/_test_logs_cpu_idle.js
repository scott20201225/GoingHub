/* Logs stream & Next-UI idle CPU regression tests:
 *   1. Empty log filter poll with zero new rows does NOT rewrite DOM repeatedly.
 *   2. #logTerminalBody declares CSS layout/paint containment (`contain:layout style paint`).
 *   3. agent_c moveNode skips nodes already parented to destination, ensureAll guards against
 *      re-triggering its own MutationObserver, and window `resize` never recursively re-triggers
 *      dispatchResizeSoon() in an infinite 40ms loop.
 *
 * Run with Node: node tests/_test_logs_cpu_idle.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

function okJson(payload){
  return {
    status: 200,
    ok: true,
    json: () => Promise.resolve(payload),
    text: () => Promise.resolve(JSON.stringify(payload)),
  };
}

// 1) CSS & terminal DOM containment assertions
assert.ok(/id="logTerminalBody"[^>]*contain:layout style paint/.test(html),
  '#logTerminalBody must enable CSS containment');
assert.ok(!/\.log-line\{[^}]*transition:background/.test(html),
  '.log-line should not register CSS transitions on 2000 rows');

// 2) Source-level verification that agent_c has no resize self-loop and guards MO observers
const agentCStart = script.indexOf('/* --- agent_c --- */');
const agentDStart = script.indexOf('/* --- agent_d --- */');
assert.ok(agentCStart > 0 && agentDStart > agentCStart);
const agentC = script.slice(agentCStart, agentDStart);

assert.ok(agentC.includes('if(!from || !to || from === to || from.parentNode === to) return;'),
  'moveNode must be idempotent when parentNode === to');
assert.ok(agentC.includes('if(reconciling) return;'),
  'agent_c ensureAll & MutationObserver must guard against re-entrancy');
assert.ok(!/window\.addEventListener\('resize',\s*function\(\)\{\s*dispatchResizeSoon\(\)/.test(agentC),
  'agent_c must NOT dispatch resize inside its own resize listener');
assert.ok(agentC.includes("if(page.classList.contains('active') && tabChanged) dispatchResizeSoon();"),
  'setAnalyticsTab should only dispatch resize when visible and tab changed');

// 3) Functional behavioral checks under stub DOM
(async () => {
  // Empty filter poll with zero new rows must NOT rewrite innerHTML repeatedly
  const queue = [
    {logs: [{id: 1, time: '10:00:00', level: 'INFO', tag: 'system', msg: 'hello'}], max_id: 1},
    {logs: [], max_id: 1},
    {logs: [], max_id: 1},
  ];
  dom.installDom({
    fetch: (url) => String(url).startsWith('/logs')
      ? Promise.resolve(okJson(queue.shift() || {logs: [], max_id: 1}))
      : Promise.resolve(okJson({authenticated: false})),
  });
  const api = new Function(script + '\nreturn {fetchNewLogs, setLogFilterLevel};')();
  const body = document.getElementById('logTerminalBody');
  let writes = 0;
  Object.defineProperty(body, 'innerHTML', {
    configurable: true,
    get(){ return ''; },
    set(){ writes += 1; },
  });
  await api.fetchNewLogs(true);
  assert.strictEqual(writes, 1);
  api.setLogFilterLevel('WARN'); // empty state -> writes once
  assert.strictEqual(writes, 2);
  await api.fetchNewLogs(false); // 0 new rows -> must NOT rewrite empty state
  await api.fetchNewLogs(false);
  assert.strictEqual(writes, 2, 'idle polls on empty filter must not rewrite DOM');

  // Verify window resize listener under __NEXT_UI__ does NOT enqueue infinite setTimeout timers
  const installed = dom.installDom({
    beforeEval: () => {},
  });
  document.documentElement.setAttribute('data-ui', 'next');
  const resizeListeners = [];
  const timeouts = [];
  const origWinAdd = window.addEventListener;
  window.addEventListener = function(name, fn, opts){
    if(name === 'resize') resizeListeners.push(fn);
    return origWinAdd.call(this, name, fn, opts);
  };
  const origSetTimeout = global.setTimeout;
  global.setTimeout = function(fn, ms){
    timeouts.push(ms);
    return origSetTimeout(fn, ms);
  };
  new Function(script)();
  const initialCount = timeouts.length;
  resizeListeners.forEach(fn => { try { fn(); } catch(e){} });
  assert.strictEqual(
    timeouts.slice(initialCount).filter(ms => ms === 40).length,
    0,
    'window resize event must NOT schedule another 40ms dispatchResizeSoon loop'
  );
  global.setTimeout = origSetTimeout;

  console.log('logs cpu idle assertions passed');
})();

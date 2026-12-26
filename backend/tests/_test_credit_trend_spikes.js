// Regression test for Issue #236: low-sample spike suppression in #modelCreditTrend.
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');

const htmlPath = path.join(__dirname, '..', 'frontend', 'dashboard.html');
const html = fs.readFileSync(htmlPath, 'utf8');

assert(html.includes('id="creditTrendHideSmall"'), 'missing #creditTrendHideSmall checkbox');
assert(html.includes('function isLowSampleCreditPoint('), 'missing isLowSampleCreditPoint helper');
assert(html.includes('credit-trend-low-badge'), 'missing low-sample badge class');
assert(html.includes("creditTrendHideSmall.addEventListener('change', renderCreditTrend)"),
       'missing #creditTrendHideSmall change listener');

// Extract isLowSampleCreditPoint + drawCreditTrend + renderCreditTrend into a minimal harness.
const helperMatch = html.match(/function isLowSampleCreditPoint\(point\)\{[\s\S]*?\n\}/);
const drawMatch = html.match(/function drawCreditTrend\(\)\{[\s\S]*?\n\}/);
const renderMatch = html.match(/function renderCreditTrend\(\)\{[\s\S]*?\n\}/);
assert(helperMatch && drawMatch && renderMatch, 'failed to extract credit trend functions');

function makeNode(tag) {
  return {
    tag,
    textContent: '',
    className: '',
    hidden: false,
    children: [],
    appendChild(child) { this.children.push(child); return child; },
    replaceChildren(...items) { this.children = items; },
    insertCell() { const td = makeNode('td'); this.children.push(td); return td; },
  };
}

function createHarness(hideSmallChecked) {
  const nodes = {
    modelCreditTrend: { hidden: false },
    creditTrendData: { hidden: true },
    creditTrendStatus: makeNode('div'),
    creditTrendRows: makeNode('tbody'),
    creditTrendCanvas: {
      clientWidth: 400,
      clientHeight: 200,
      width: 0,
      height: 0,
      drawnLabels: [],
      arcs: [],
      getContext() {
        return {
          scale() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
          arc(_x, _y, _r) { nodes.creditTrendCanvas.arcs.push(_y); },
          fill() {},
          fillText(text) { nodes.creditTrendCanvas.drawnLabels.push(text); },
          set font(_) {}, set fillStyle(_) {}, set strokeStyle(_) {},
          set textAlign(_) {}, set textBaseline(_) {}, set lineWidth(_) {},
        };
      },
    },
  };
  const ctx = {
    $: (id) => nodes[id],
    document: {
      createDocumentFragment: () => makeNode('fragment'),
      createElement: (tag) => makeNode(tag),
    },
    window: { devicePixelRatio: 1 },
    seriesColor: (name) => name,
    formatTrendNumber: (n) => String(n),
    fullNum: (n) => String(n),
    creditTrendPanel: nodes.modelCreditTrend,
    creditTrendModel: { value: 'glm-5.2' },
    creditTrendHideSmall: { checked: hideSmallChecked },
    creditTrendResult: null,
    creditTrendRows: [],
  };
  const fn = new Function(
    'ctx',
    `with (ctx) {
      ${helperMatch[0]}
      ${drawMatch[0]}
      ${renderMatch[0]}
      return { isLowSampleCreditPoint, drawCreditTrend, renderCreditTrend, setResult(r){ creditTrendResult = r; } };
    }`
  );
  return { nodes, api: fn(ctx) };
}

// 1. Threshold check
{
  const { api } = createHarness(true);
  assert.strictEqual(api.isLowSampleCreditPoint({ samples: 2, tokens: 184 }), true);
  assert.strictEqual(api.isLowSampleCreditPoint({ samples: 10, tokens: 184 }), false);
  assert.strictEqual(api.isLowSampleCreditPoint({ samples: 2, tokens: 100000 }), false);
  assert.strictEqual(api.isLowSampleCreditPoint(null), false);
}

const sampleData = {
  dates: ['2026-12-20', '2026-12-21', '2026-12-22'],
  models: [{
    model: 'glm-5.2',
    points: [
      { date: '2026-12-20', credits_per_100m_tokens: 120, credits: 1.2, tokens: 1000000, samples: 50 },
      { date: '2026-12-21', credits_per_100m_tokens: 21739, credits: 0.04, tokens: 184, samples: 2 },
      { date: '2026-12-22', credits_per_100m_tokens: 140, credits: 1.4, tokens: 1000000, samples: 60 },
    ],
  }],
};

// 2. Hidden by default: spike excluded from Y axis & curve, badge shown in table
{
  const { nodes, api } = createHarness(true);
  api.setResult(sampleData);
  api.renderCreditTrend();
  assert(nodes.creditTrendStatus.textContent.includes('已隐藏 1 天小样本'), nodes.creditTrendStatus.textContent);
  assert.strictEqual(nodes.creditTrendCanvas.arcs.length, 2, 'only 2 reliable dots should be plotted');
  const yLabels = nodes.creditTrendCanvas.drawnLabels.slice(0, 5).map(s => Number(String(s).replace(/,/g, '')));
  assert(Math.max(...yLabels) < 500, `Y axis polluted by spike: ${yLabels}`);
  const rows = nodes.creditTrendRows.children[0].children;
  // Reversed order: 22, 21 (low sample), 20
  assert.strictEqual(rows[1].children[0].children.length, 1, 'low-sample row should have badge');
  assert.strictEqual(rows[1].children[0].children[0].textContent, '小样本');
}

// 3. Unchecked: all 3 points plotted including spike
{
  const { nodes, api } = createHarness(false);
  api.setResult(sampleData);
  api.renderCreditTrend();
  assert(nodes.creditTrendStatus.textContent.includes('已显示全部日期'), nodes.creditTrendStatus.textContent);
  assert.strictEqual(nodes.creditTrendCanvas.arcs.length, 3, 'all 3 dots should be plotted when unchecked');
}

// 4. All points low-sample & zero value: should not throw or produce NaN
{
  const { nodes, api } = createHarness(true);
  api.setResult({
    dates: ['2026-12-20'],
    models: [{
      model: 'glm-5.2',
      points: [{ date: '2026-12-20', credits_per_100m_tokens: 0, credits: 0, tokens: 50, samples: 1 }],
    }],
  });
  api.renderCreditTrend();
  assert(nodes.creditTrendStatus.textContent.includes('均为小样本'), nodes.creditTrendStatus.textContent);
  assert.strictEqual(nodes.creditTrendCanvas.arcs.length, 1, 'single low-sample dot should still draw');
}

console.log('PASS _test_credit_trend_spikes.js');

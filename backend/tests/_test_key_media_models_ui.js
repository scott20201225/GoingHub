/* API Key 模型准入选择器：补充媒体模型（生图/生视频）与嵌入模型 bge-m3，
 * 按分组展示、提供「全选对话 / 全选媒体」快捷按钮、保留已保存的离线模型 ID。
 *
 * Run with Node: node tests/_test_key_media_models_ui.js
 */
'use strict';

const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

/* ---- 1. 结构与三语词典 ------------------------------------------------- */

assert.ok(/async function loadKeyExtraModelCatalog\(row\)/.test(script),
  '缺少 loadKeyExtraModelCatalog(row)');
assert.ok(/function setKeyModelsByKind\(i, kind, on\)/.test(script),
  '缺少 setKeyModelsByKind(i, kind, on)');
assert.ok(html.includes("setKeyModelsByKind(' + i + ',\\'chat\\',true)"),
  '模型选择器工具栏缺少「全选对话」按钮');
assert.ok(html.includes("setKeyModelsByKind(' + i + ',\\'media\\',true)"),
  '模型选择器工具栏缺少「全选媒体」按钮');

const EN_NEW = {
  '全选对话': 'Select chat',
  '全选媒体': 'Select media',
  '对话模型': 'Chat models',
  '媒体与嵌入模型': 'Media & embedding models',
  '已保存的其它模型': 'Saved other models',
  '生图': 'Image',
  '生视频': 'Video',
  '嵌入': 'Embedding',
};
for (const [zh, en] of Object.entries(EN_NEW)) {
  const pair = "'" + zh + "': '" + en + "'";
  assert.ok(html.includes(pair), '英文词典缺少：' + pair);
}
const HANT_NEW = {
  '全选对话': '全選對話',
  '全选媒体': '全選媒體',
  '对话模型': '對話模型',
  '媒体与嵌入模型': '媒體與嵌入模型',
  '已保存的其它模型': '已儲存的其他模型',
  '生图': '生圖',
  '生视频': '生影片',
  '嵌入': '嵌入',
};
for (const [zh, hant] of Object.entries(HANT_NEW)) {
  const pair = '"' + zh + '": "' + hant + '"';
  assert.ok(html.includes(pair), '繁體詞典缺少：' + pair);
}

/* ---- 2. DOM 桩与脚本求值 ----------------------------------------------- */

dom.installDom();
const calls = [];
let mediaBlockedRealms = new Set();

function parsePickerDom(markup) {
  const groups = [];
  const groupRe = /<div class="key-pick-group">([\s\S]*?)<\/div>\s*(?=<div class="key-pick-group">|$)/g;
  const rowRe = /<label class="key-pick-row" data-kind="([^"]*)" data-search="([^"]*)"[^>]*><input type="checkbox" value="([^"]*)"( checked)?[^>]*>/g;
  let gm;
  while ((gm = groupRe.exec(markup)) !== null) {
    const rows = [];
    const block = gm[1];
    let rm;
    rowRe.lastIndex = 0;
    while ((rm = rowRe.exec(block)) !== null) {
      const cb = {
        value: rm[3],
        checked: Boolean(rm[4]),
      };
      const rowEl = {
        _kind: rm[1],
        _search: rm[2],
        _checkbox: cb,
        style: {display: 'flex'},
        getAttribute: (name) => (name === 'data-kind' ? rowEl._kind : (name === 'data-search' ? rowEl._search : null)),
        querySelectorAll: (sel) => (sel === 'input[type=checkbox]' ? [cb] : []),
      };
      rows.push(rowEl);
    }
    const grpEl = {
      _rows: rows,
      style: {display: ''},
      querySelectorAll: (sel) => (sel === '.key-pick-row' ? rows : []),
    };
    groups.push(grpEl);
  }
  return groups;
}

const modelListEl = {
  _html: '',
  _groups: [],
  set innerHTML(val) {
    this._html = String(val || '');
    this._groups = parsePickerDom(this._html);
  },
  get innerHTML() {
    return this._html;
  },
  querySelectorAll(sel) {
    if (sel === '.key-pick-group') return this._groups;
    const allRows = [];
    this._groups.forEach(g => g._rows.forEach(r => allRows.push(r)));
    if (sel === '.key-pick-row') return allRows;
    const m = /^\.key-pick-row\[data-kind="([^"]+)"\] input\[type=checkbox\]$/.exec(sel);
    if (m) {
      return allRows.filter(r => r._kind === m[1]).map(r => r._checkbox);
    }
    if (sel === 'input[type=checkbox]') {
      return allRows.map(r => r._checkbox);
    }
    return [];
  },
};
const searchInputEl = {value: ''};
const origGetById = global.document.getElementById;
global.document.getElementById = function (id) {
  if (id === 'editKeyModelList_0') return modelListEl;
  if (id === 'editKeyModelSearch_0') return searchInputEl;
  return origGetById.call(global.document, id);
};

global.fetch = function (url) {
  const u = String(url);
  calls.push(u);
  if (u === '/v1/models?realm=intl') {
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve({data: [{id: 'deepseek-v4.1-flash'}]}),
      text: () => Promise.resolve(JSON.stringify({data: [{id: 'deepseek-v4.1-flash'}]})),
    });
  }
  if (u === '/v1/models?realm=cn') {
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve({data: [{id: 'glm-5.3'}]}),
      text: () => Promise.resolve(JSON.stringify({data: [{id: 'glm-5.3'}]})),
    });
  }
  if (u === '/v1/media/models?realm=intl') {
    if (mediaBlockedRealms.has('intl')) {
      const errBody = JSON.stringify({error: {message: 'text only pool'}});
      return Promise.resolve({
        status: 403, ok: false,
        json: () => Promise.resolve(JSON.parse(errBody)),
        text: () => Promise.resolve(errBody),
      });
    }
    const payload = {
      realm: 'intl', enabled: true,
      models: [
        {id: 'hy-image-3.5', name: 'HunyuanImage 3.5', tags: ['text-to-image', 'image-to-image']},
        {id: 'kling-video-v3', name: 'Kling Video V3', tags: ['text-to-video', 'image-to-video']},
      ],
    };
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  }
  if (u === '/v1/media/models?realm=cn') {
    if (mediaBlockedRealms.has('cn')) {
      const errBody = JSON.stringify({error: {message: 'no media account'}});
      return Promise.resolve({
        status: 502, ok: false,
        json: () => Promise.resolve(JSON.parse(errBody)),
        text: () => Promise.resolve(errBody),
      });
    }
    const payload = {
      realm: 'cn', enabled: true,
      models: [
        {id: 'hunyuan-image-alpha', name: '混元生图', tags: ['text-to-image']},
        {id: 'kling-video-v3', name: 'Kling Video V3', tags: ['text-to-video', 'image-to-video']},
        {id: 'minimax-video-h3', name: 'MiniMax Video', tags: ['text-to-video']},
      ],
    };
    return Promise.resolve({
      status: 200, ok: true,
      json: () => Promise.resolve(payload),
      text: () => Promise.resolve(JSON.stringify(payload)),
    });
  }
  return Promise.resolve({
    status: 200, ok: true,
    json: () => Promise.resolve({data: []}),
    text: () => Promise.resolve(JSON.stringify({data: []})),
  });
};

const realLog = console.log;
console.log = () => {};
const api = new Function(script + `
  return {
    loadKeyExtraModelCatalog: loadKeyExtraModelCatalog,
    renderKeyPickers: renderKeyPickers,
    setKeyModelsByKind: setKeyModelsByKind,
    filterKeyModelPicker: filterKeyModelPicker,
    setRows: function(rows){ API_KEY_ROWS = rows; },
    getRows: function(){ return API_KEY_ROWS; },
    clearCaches: function(){
      window.KEY_MODEL_CATALOG_CACHE = {};
      window.KEY_EXTRA_MODEL_CATALOG_CACHE = {};
    },
  };`)();
console.log = realLog;

/* ---- 3. 行为用例 ------------------------------------------------------- */

(async function () {
  // Case A: intl Key fetches /v1/media/models?realm=intl + includes bge-m3
  api.clearCaches();
  calls.length = 0;
  const intlExtras = await api.loadKeyExtraModelCatalog({realm: 'intl'});
  assert.deepStrictEqual(calls, ['/v1/media/models?realm=intl']);
  assert.deepStrictEqual(
    intlExtras.map(m => [m.id, m._kind]),
    [['hy-image-3.5', 'image'], ['kling-video-v3', 'video'], ['bge-m3', 'embedding']],
    '国际版 Key 应列出国际版生图/生视频模型与 bge-m3 嵌入模型'
  );

  // Case B: codearts Key does not request /v1/media/models and returns []
  calls.length = 0;
  const caExtras = await api.loadKeyExtraModelCatalog({realm: 'codearts'});
  assert.deepStrictEqual(calls, []);
  assert.deepStrictEqual(caExtras, [], 'CodeArts 出口没有 WorkBuddy 媒体模型');

  // Case C: unbound Key merges intl + cn and deduplicates kling-video-v3
  api.clearCaches();
  calls.length = 0;
  const allExtras = await api.loadKeyExtraModelCatalog({});
  assert.deepStrictEqual(calls, ['/v1/media/models?realm=intl', '/v1/media/models?realm=cn']);
  assert.deepStrictEqual(
    allExtras.map(m => m.id),
    ['hy-image-3.5', 'kling-video-v3', 'hunyuan-image-alpha', 'minimax-video-h3', 'bge-m3'],
    '未绑定出口的 Key 应合并去重双区媒体与嵌入模型'
  );

  // Case D: /v1/media/models 不可用时静默降级，仍返回 bge-m3
  api.clearCaches();
  mediaBlockedRealms = new Set(['intl', 'cn']);
  const degraded = await api.loadKeyExtraModelCatalog({realm: 'intl'});
  assert.deepStrictEqual(degraded.map(m => m.id), ['bge-m3']);
  mediaBlockedRealms = new Set();

  // Case E: renderKeyPickers 分组渲染 + 保留离线已勾选模型 ID
  api.clearCaches();
  window.REALM_OPTIONS = ['intl', 'cn'];
  api.setRows([{realm: 'intl', models: ['hy-image-3.5', 'custom-offline-model'], accounts: []}]);
  await api.renderKeyPickers(0);
  assert.ok(modelListEl.innerHTML.includes('对话模型'), '应渲染「对话模型」分组标题');
  assert.ok(modelListEl.innerHTML.includes('媒体与嵌入模型'), '应渲染「媒体与嵌入模型」分组标题');
  assert.ok(modelListEl.innerHTML.includes('已保存的其它模型'), '应渲染「已保存的其它模型」保留区');
  assert.ok(modelListEl.innerHTML.includes('value="hy-image-3.5" checked'), '已保存的媒体模型应回显勾选');
  assert.ok(modelListEl.innerHTML.includes('value="custom-offline-model" checked'), '离线已保存模型不应在编辑时丢失');
  assert.ok(modelListEl.innerHTML.includes('>生图</span>'), '生图模型应显示「生图」徽章');
  assert.ok(modelListEl.innerHTML.includes('>生视频</span>'), '生视频模型应显示「生视频」徽章');
  assert.ok(modelListEl.innerHTML.includes('>嵌入</span>'), '嵌入模型应显示「嵌入」徽章');

  // Case F: setKeyModelsByKind 分别批量勾选对话 / 媒体而不互相覆盖
  api.setRows([{realm: 'intl', models: ['ds-*'], accounts: []}]);
  await api.renderKeyPickers(0);
  api.setKeyModelsByKind(0, 'chat', true);
  assert.deepStrictEqual(
    api.getRows()[0].models,
    ['ds-*', 'deepseek-v4.1-flash'],
    '全选对话只勾选对话模型且保留通配符'
  );
  api.setKeyModelsByKind(0, 'media', true);
  assert.deepStrictEqual(
    api.getRows()[0].models,
    ['ds-*', 'bge-m3', 'deepseek-v4.1-flash', 'hy-image-3.5', 'kling-video-v3'],
    '全选媒体追加媒体与嵌入模型而不冲掉对话选择'
  );

  // Case G: 搜索中文类型词能过滤并隐藏空分组
  searchInputEl.value = '视频';
  api.filterKeyModelPicker(0);
  const chatGroup = modelListEl._groups[0];
  const mediaGroup = modelListEl._groups[1];
  assert.strictEqual(chatGroup.style.display, 'none', '无匹配行时应隐藏空分组');
  assert.strictEqual(mediaGroup.style.display, '', '有匹配行时应显示分组');
  const visibleMedia = mediaGroup._rows.filter(r => r.style.display === 'flex').map(r => r._checkbox.value);
  assert.deepStrictEqual(visibleMedia, ['kling-video-v3']);

  console.log('_test_key_media_models_ui.js: all assertions passed');
})().catch(err => {
  console.error(err && err.stack || err);
  process.exit(1);
});

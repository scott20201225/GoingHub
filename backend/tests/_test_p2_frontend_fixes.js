/* Regression tests for frontend P2 fixes + import default-disabled toggle. */
'use strict';
const assert = require('assert');
const {dashboardHtml, dashboardScript} = require('./_dashboard_source.js');
const dom = require('./_dom_stub.js');

const html = dashboardHtml();
const script = dashboardScript();

// 1. CSS: .acct-col-grip[hidden] overrides display:block
assert.ok(/\.acct-col-grip\[hidden\]\s*\{\s*display\s*:\s*none\s*!important\s*\}/.test(html),
  'missing .acct-col-grip[hidden]{display:none!important}');

// 2. Import modal has default-disabled checkbox and i18n
assert.ok(/id="importDefaultDisabled"/.test(html), 'missing #importDefaultDisabled checkbox');
assert.ok(html.includes("'导入后默认停用': 'Disable after import'"), 'missing EN i18n for 导入后默认停用');
assert.ok(html.includes('"导入后默认停用": "匯入後預設停用"'), 'missing zh-Hant i18n for 导入后默认停用');

let fetchImpl = () => Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve('{}')});
dom.installDom({fetch: (...args) => fetchImpl(...args)});

const api = new Function(script + `
  return {
    SORT_COL_KINDS,
    accountGroupHeaderRow,
    openImport,
    commitImport,
    setImportRows: rows => { importRows = rows; },
    a2OpenEditAccount: window.a2OpenEditAccount,
    saveSingleKey,
    saveApiKeys,
    setApiKeyRows: rows => { API_KEY_ROWS = rows; },
    getApiKeyRows: () => API_KEY_ROWS,
    loadModels,
    setPanelReady: v => { PANEL_READY = v; },
    switchMainTab,
    getModelsData: () => window.MODELS_DATA,
    setViewRealm: r => { window.VIEW_REALM = r; },
    setAccountGroupFilter: g => { ACCOUNT_FILTERS.group = g; },
    ACCT_GROUP_NONE,
    ACCT_GROUP_EXCLUDE_PREFIX,
  };`)();

(async () => {
  // 3. SORT_COL_KINDS.modelsTable matches 12 <th> columns
  const mthead = html.match(/<table id="modelsTable"[\s\S]*?<thead>([\s\S]*?)<\/thead>/);
  assert.ok(mthead, 'modelsTable thead not found');
  const thCount = (mthead[1].match(/<th\b/g) || []).length;
  assert.equal(thCount, 12, 'expected 12 modelsTable th columns');
  assert.equal(api.SORT_COL_KINDS.modelsTable.length, 12, 'SORT_COL_KINDS.modelsTable length must be 12');
  assert.strictEqual(api.SORT_COL_KINDS.modelsTable[8], null, '思考控制 column must be null');
  assert.strictEqual(api.SORT_COL_KINDS.modelsTable[10], null, '连通性 column must be null');
  assert.strictEqual(api.SORT_COL_KINDS.modelsTable[11], null, '对外名称 column must be null');

  // 4. accountGroupHeaderRow uses colspan="17"
  const grpHtml = api.accountGroupHeaderRow('Team A', [{uid: 'a', enabled: true}]);
  assert.ok(/colspan="17"/.test(grpHtml), 'group header must span 17 cols: ' + grpHtml);

  // 5. Synthetic group filter values must not leak into openImport or a2OpenEditAccount
  api.setAccountGroupFilter(api.ACCT_GROUP_NONE);
  document.getElementById('importGroup').value = 'dirty';
  api.openImport();
  assert.equal(document.getElementById('importGroup').value, '', 'openImport must clear ACCT_GROUP_NONE');

  api.setAccountGroupFilter(api.ACCT_GROUP_EXCLUDE_PREFIX + 'Team X');
  api.openImport();
  assert.equal(document.getElementById('importGroup').value, '', 'openImport must clear exclude filter');

  const srcGrp = document.getElementById('accountGroupFilter');
  srcGrp.options = [
    {value: ''},
    {value: api.ACCT_GROUP_NONE},
    {value: api.ACCT_GROUP_EXCLUDE_PREFIX + 'Team A'},
    {value: 'Team "B"'},
  ];
  window.ACCOUNTS = [{uid: 'u1', nickname: 'n1', realm: 'intl', group: '', note: '', weight: 1}];
  document.getElementById('a2AcctEditDialog').showModal = () => {};
  api.a2OpenEditAccount('u1');
  const dlHtml = document.getElementById('a2EditGroupList').innerHTML;
  assert.ok(!dlHtml.includes(api.ACCT_GROUP_NONE), 'datalist must exclude ACCT_GROUP_NONE');
  assert.ok(!dlHtml.includes(api.ACCT_GROUP_EXCLUDE_PREFIX), 'datalist must exclude exclude prefix');
  assert.ok(dlHtml.includes('Team &quot;B&quot;'), 'datalist must escape quotes: ' + dlHtml);

  // 6. commitImport sends defaultDisabled only when checked
  const posted = [];
  fetchImpl = (url, opts) => {
    posted.push({url: String(url), body: JSON.parse(opts.body || '{}')});
    return Promise.resolve({ok: true, status: 200,
      json: () => Promise.resolve({result: {added: ['x'], updated: [], skipped: [], invalid: []}, accounts: []}),
      text: () => Promise.resolve('{}')});
  };
  api.setImportRows([{uid: 'x', accessToken: 'a.b.c'}]);
  document.getElementById('importOverwrite').checked = false;
  document.getElementById('importDefaultDisabled').checked = true;
  document.getElementById('importGroup').value = 'New';
  await api.commitImport({disabled: false, textContent: ''});
  assert.equal(posted[0].body.defaultDisabled, true, 'expected defaultDisabled:true when checked');

  posted.length = 0;
  api.setImportRows([{uid: 'x', accessToken: 'a.b.c'}]);
  document.getElementById('importDefaultDisabled').checked = false;
  await api.commitImport({disabled: false, textContent: ''});
  assert.ok(!('defaultDisabled' in posted[0].body), 'must omit defaultDisabled when unchecked');

  // 7. saveSingleKey restores btn.disabled, _editing and row snapshot on failure
  api.setApiKeyRows([{id: 'k1', name: 'orig', realm: 'intl', key: 'sk-old', enabled: true, _editing: true, credit_limit: 10, credit_used: 0}]);
  document.getElementById('editKeyName_0').value = 'changed';
  document.getElementById('editKeyRealm_0').value = 'cn';
  document.getElementById('editKeyValue_0').value = 'sk-new';
  document.getElementById('editKeyCredit_0').value = '0';
  document.getElementById('editKeyCreditRemain_0').checked = true;
  const saveBtn = {disabled: false};
  fetchImpl = () => Promise.resolve({ok: false, status: 500,
    json: () => Promise.resolve({error: {message: 'boom'}}),
    text: () => Promise.resolve('{"error":{"message":"boom"}}')});
  await api.saveSingleKey(0, saveBtn);
  assert.equal(saveBtn.disabled, false, 'button must be re-enabled after failed saveSingleKey');
  const rowAfter = api.getApiKeyRows()[0];
  assert.equal(rowAfter._editing, true, '_editing must remain true after failure');
  assert.equal(rowAfter.name, 'orig', 'row name must roll back after failure');
  assert.equal(rowAfter.enabled, true, 'row enabled must roll back after failure');

  // 8. saveApiKeys returns true even if post-save loadSettings fails
  fetchImpl = url => {
    if (String(url) === '/settings/save') {
      return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve({ok: true}), text: () => Promise.resolve('{"ok":true}')});
    }
    return Promise.resolve({ok: false, status: 502, json: () => Promise.resolve({error: {message: 'reload fail'}}), text: () => Promise.resolve('{"error":{"message":"reload fail"}}')});
  };
  const okSave = await api.saveApiKeys();
  assert.equal(okSave, true, 'saveApiKeys must not report failure when /settings/save succeeded');

  // 9. loadModels drops stale response from previous realm
  let resolveIntl, resolveCn;
  fetchImpl = url => new Promise(res => {
    if (String(url).includes('realm=intl')) resolveIntl = () => res({ok: true, status: 200, json: () => Promise.resolve({data: [{id: 'intl-old'}]})});
    else resolveCn = () => res({ok: true, status: 200, json: () => Promise.resolve({data: [{id: 'cn-new'}]})});
  });
  api.setViewRealm('intl');
  const pIntl = api.loadModels();
  api.setViewRealm('cn');
  const pCn = api.loadModels();
  resolveCn();
  await pCn;
  resolveIntl();
  await pIntl;
  assert.equal(api.getModelsData()[0].id, 'cn-new', 'stale intl loadModels response must not overwrite cn data');

  console.log('p2 frontend fixes assertions passed');
})().catch(e => {
  console.error(e && e.stack || e);
  process.exit(1);
});

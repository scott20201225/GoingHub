/* 刷新凭证：账号工具栏的批量按钮，等价于对每个账号点一次「刷新凭证」。
 *
 * 后端 /accounts/refresh 支持单 uid 刷新并返回最新 account 视图。
 * 看板以 3 并发逐号请求，实时在按钮上显示「刷新中... done/total」，并用
 * patchAccountRowInDom 原地更新单行，刷新期间不销毁重建表格。
 *
 * Run with Node: node tests/_test_refresh_all_credentials.js
 */
const assert = require('assert');

const html = require('./_dashboard_source.js').dashboardHtml();

const start = html.indexOf('async function refreshAccounts');
const end = html.indexOf('async function setAll');
assert.ok(start > 0 && end > start,
  'dashboard.html 里找不到 refreshAccounts，测试需要更新');

const source = html.slice(start, end);

function makeHarness(response, scope) {
  const calls = { posts: [], toasts: [], loads: 0, patched: [], inFlight: 0, maxInFlight: 0 };
  const win = { ACCOUNTS: ((scope && scope.uids) || ['a', 'b']).map(u => ({ uid: u })) };
  const patchAccountRowInDom = acct => { calls.patched.push(acct.uid); return true; };
  const postJSON = async (url, body) => {
    calls.posts.push({ url, body });
    calls.inFlight++;
    calls.maxInFlight = Math.max(calls.maxInFlight, calls.inFlight);
    try {
      if (typeof response === 'function') return await response(url, body);
      if (response instanceof Error) throw response;
      return response;
    } finally {
      calls.inFlight--;
    }
  };
  const toast = (msg, kind) => calls.toasts.push({ msg, kind });
  const loadAccounts = async () => { calls.loads++; };
  const acctScopeUids = () => scope || { uids: ['a', 'b'], selected: false };
  const factory = new Function(
    'window', 'postJSON', 'toast', 'loadAccounts', 'acctScopeUids', 'patchAccountRowInDom',
    source + '\nreturn refreshAccounts;'
  );
  return { fn: factory(win, postJSON, toast, loadAccounts, acctScopeUids, patchAccountRowInDom), calls, win };
}

function makeButton() {
  return { disabled: false, textContent: '刷新凭证' };
}

(async () => {
  // 1) 逐号并发刷新（上限 3），实时更新进度并原地更新单行
  {
    const h = makeHarness(async (_url, body) => {
      await new Promise(r => setImmediate(r));
      return { results: [{ uid: body.uid, ok: true }], account: { uid: body.uid, expiresIn: '24h' } };
    }, { uids: ['a', 'b', 'c', 'd'], selected: false });
    const btn = makeButton();
    await h.fn(btn);
    assert.strictEqual(h.calls.posts.length, 4, '应逐个账号请求 /accounts/refresh');
    assert.ok(h.calls.posts.every(p => p.url === '/accounts/refresh' && typeof p.body.uid === 'string'));
    assert.ok(h.calls.maxInFlight <= 3, '并发上限应不超过 3，实际 ' + h.calls.maxInFlight);
    assert.deepStrictEqual(h.calls.patched.sort(), ['a', 'b', 'c', 'd'], '应逐行原地更新而非整表重建');
    assert.strictEqual(h.calls.toasts[0].msg, '刷新完成: 4/4');
    assert.strictEqual(h.calls.toasts[0].kind, 'ok');
    assert.strictEqual(btn.disabled, false);
    assert.strictEqual(btn.textContent, '刷新凭证');
  }

  // 1b) 勾选时作用范围只有勾选的号
  {
    const h = makeHarness({ results: [{ uid: 'x', ok: true }] },
                          { uids: ['x'], selected: true });
    await h.fn(makeButton());
    assert.deepStrictEqual(h.calls.posts[0].body, { uid: 'x' },
      '勾选后只应刷新勾选的账号');
  }

  // 1c) 作用范围为空时不发请求，只提示
  {
    const h = makeHarness({ results: [] }, { uids: [], selected: false });
    const btn = makeButton();
    await h.fn(btn);
    assert.strictEqual(h.calls.posts.length, 0, '空范围不应发请求');
    assert.strictEqual(h.calls.toasts.length, 1);
    assert.strictEqual(h.calls.toasts[0].msg, '当前没有可刷新的账号');
    assert.strictEqual(h.calls.toasts[0].kind, 'warn');
    assert.strictEqual(btn.disabled, false, '空范围返回后按钮不能停在禁用态');
    assert.strictEqual(btn.textContent, '刷新凭证');
  }

  // 2) 全部成功：报「刷新完成: 2/2」，用 ok 配色
  {
    const h = makeHarness((_u, b) => ({ results: [{ uid: b.uid, ok: true }] }));
    await h.fn(makeButton());
    assert.strictEqual(h.calls.toasts.length, 1, '全成功不该再弹第二条');
    assert.strictEqual(h.calls.toasts[0].msg, '刷新完成: 2/2');
    assert.strictEqual(h.calls.toasts[0].kind, 'ok');
  }

  // 3) 部分失败：第一条报完成数并降级成 warn，第二条带出错误与失败条数
  {
    const map = {
      a: { uid: 'a', ok: true },
      b: { uid: 'b', ok: false, error: 'HTTP 401' },
      c: { uid: 'c', ok: false, error: 'HTTP 401' },
    };
    const h = makeHarness((_u, b) => ({ results: [map[b.uid]] }),
                          { uids: ['a', 'b', 'c'], selected: false });
    await h.fn(makeButton());
    assert.strictEqual(h.calls.toasts[0].msg, '刷新完成: 1/3');
    assert.strictEqual(h.calls.toasts[0].kind, 'warn', '有失败时完成提示不能再报绿');
    assert.strictEqual(h.calls.toasts[1].msg, '刷新失败: HTTP 401 (2)',
      '失败提示要带上原因和条数');
    assert.strictEqual(h.calls.toasts[1].kind, 'bad');
  }

  // 4) 后端没给 error 时兜底成「未知错误」，不能出现 undefined
  {
    const h = makeHarness({ results: [{ uid: 'a', ok: false }] }, { uids: ['a'], selected: false });
    await h.fn(makeButton());
    assert.strictEqual(h.calls.toasts[1].msg, '刷新失败: 未知错误 (1)');
  }

  // 5) 请求本身失败（网络 / 面板会话过期）：全异常时报 bad，不留假成功
  {
    const h = makeHarness(new Error('unauthorized'));
    await h.fn(makeButton());
    assert.strictEqual(h.calls.toasts.length, 1);
    assert.strictEqual(h.calls.toasts[0].msg, '刷新失败: unauthorized');
    assert.strictEqual(h.calls.toasts[0].kind, 'bad');
  }

  // 6) 无论成败都要重画账号卡片，否则刷新后的新凭证不在面板上体现
  {
    const h = makeHarness({ results: [{ uid: 'a', ok: true }] }, { uids: ['a'], selected: false });
    await h.fn(makeButton());
    assert.strictEqual(h.calls.loads, 1, '刷新后必须重载账号列表');
  }

  // 7) 按钮在飞行期间禁用并实时显示 done/total 进度，结束后复位
  {
    const resolvers = [];
    const h = makeHarness(() => new Promise(res => resolvers.push(res)),
                          { uids: ['a', 'b'], selected: false });
    const btn = makeButton();
    const pending = h.fn(btn);
    assert.strictEqual(btn.disabled, true, '请求在飞时应禁用按钮，防连点');
    assert.strictEqual(btn.textContent, '刷新中...');
    resolvers[0]({ results: [{ uid: 'a', ok: true }] });
    await new Promise(r => setImmediate(r));
    assert.strictEqual(btn.textContent, '刷新中... 1/2');
    resolvers[1]({ results: [{ uid: 'b', ok: true }] });
    await pending;
    assert.strictEqual(btn.disabled, false);
    assert.strictEqual(btn.textContent, '刷新凭证');
  }

  // 8) 没传按钮也不能炸（按钮是可选的）
  {
    const h = makeHarness({ results: [{ uid: 'a', ok: true }] }, { uids: ['a'], selected: false });
    await h.fn();
    assert.strictEqual(h.calls.toasts[0].msg, '刷新完成: 1/1');
  }

  // 9) 工具栏里真的挂了这个按钮，并且指向 refreshAccounts
  {
    const bar = html.slice(html.indexOf('<div class="toolbar">'),
                           html.indexOf('<div id="accounts">'));
    assert.ok(/onclick="refreshAccounts\(this\)"/.test(bar),
      '账号工具栏里找不到刷新凭证按钮');
    assert.ok(/>刷新凭证</.test(bar), '按钮文案应为「刷新凭证」');
  }

  // 10) 英文词条齐全，切到 EN 时按钮不会是中文
  {
    assert.ok(/'刷新凭证':\s*'Refresh token'/.test(html),
      'DICT 里缺少「刷新凭证」的英文词条');
  }

  console.log('ok - refresh all credentials (11 checks)');
})();

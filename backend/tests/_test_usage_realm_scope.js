/* 用量页统计范围跟随顶栏（含「全部」）。
 *
 * 断言四件事：
 *   1. 用量页的 KPI / 趋势 / 维度表 / 性能矩阵走同一个 usageScopeRealm()；
 *   2. 「最近请求」与「模型积分趋势」用同一个范围；
 *   3. 顶栏菜单有无「全部」项，且只在用量页可见；
 *   4. 切走用量页时把 all 收回默认出口，不影响账号/网关页。
 *
 * Run with Node: node tests/_test_usage_realm_scope.js
 */
'use strict';
const assert = require('assert');
const {dashboardHtml} = require('./_dashboard_source.js');
const html = dashboardHtml();
let n = 0;
function check(label, ok, detail){ n++; assert.ok(ok, label + (detail===undefined?'':' -> '+detail)); }

check(/function usageScopeRealm\(\)\{\s*return window\.VIEW_REALM === "all" \? "all" : \(window\.VIEW_REALM \|\| "all"\);\s*\}/.test(html),
  '缺少 usageScopeRealm()');
check(/let q = '\?realm=' \+ encodeURIComponent\(usageScopeRealm\(\)\)/.test(html),
  'analyticsQuery 没有跟随 usageScopeRealm()');
check(/new URLSearchParams\(\{range: state\.range, realm: usageScopeRealm\(\)\}\)/.test(html),
  'usageBoardQuery 没有带 realm');
check(/api\('\/usage\/recent\?limit=12&realm=' \+ encodeURIComponent\(usageScopeRealm\(\)\)/.test(html),
  '最近请求没有跟随 usageScopeRealm()');
check(/query\.set\('realm', usageScopeRealm\(\)\)/.test(html),
  '模型积分趋势没有跟随 usageScopeRealm()');
check(/data-realm="all" data-analytics-only="1"/.test(html),
  '顶栏缺少「全部」菜单项');
check(/if\(r === "all"\)\{\s*await Promise\.all\(\[loadModels\(\), loadAnalytics\(\), refresh\(\)\]\);\s*return;\s*\}/.test(html),
  'switchViewRealm 没有 all 分支');
check(/tab !== 'analytics' && window\.VIEW_REALM === 'all'/.test(html),
  '切走用量页没有把 all 收回默认出口');
check(/id="analyticsRealmSeg"/.test(html), '用量页缺少显式出口筛选条');
check(/data-realm="all" class="on">全部/.test(html)
      && /data-realm="cn">国内版/.test(html)
      && /data-realm="intl">国际版/.test(html)
      && /data-realm="codearts">CodeArts/.test(html),
  '出口筛选缺少全部/国内/国际/CodeArts');
check(/if\(currentMainTab === 'analytics' && !viewFromUrl\) window\.VIEW_REALM = 'all';/.test(html),
  '直接打开用量页没有默认全部');
check(/setViewRealm\(realm\);\s*window\.updateUI\(\);\s*if\(typeof window\.syncHeaderRealmPill === 'function'\) window\.syncHeaderRealmPill\(\);\s*syncAnalyticsRealmButtons\(\);\s*\/\/ 本页专用筛选：只重取用量数据，不把账号\/模型目录页也刷新一遍。\s*await \(window\.wbaReloadUsage \? window\.wbaReloadUsage\(\) : window\.loadAnalytics\(\)\);/.test(html),
  'setAnalyticsRealm 没有同步视图并通过本页入口刷新用量与请求列表');
check(/window\.wbaReloadUsage = function\(\)\{\s*return Promise\.all\(\[loadRange\(false, true\), loadRecent\(\)\]\);/.test(html),
  'B 版用量页没有暴露 loadRange + loadRecent 刷新入口');
check(/const seq = \+\+recentListSeq;\s*const scope = usageScopeRealm\(\);/.test(html)
      && /if\(seq !== recentListSeq \|\| scope !== usageScopeRealm\(\)\) return;/.test(html),
  '请求列表没有代次与出口防乱序保护');
check(/recentListSeq\+\+;\s*recentListRevision = '';\s*recentListRows = \[\];/.test(html),
  '切换出口没有作废旧 revision 与旧响应');

// 真实执行 loadRecent：慢 cn 不得覆盖先完成的 all。
const vm = require('vm');
const recentStart = html.indexOf('let recentListRevision');
const recentEnd = html.indexOf('let WBA_GEN = 0;', recentStart);
check(recentStart >= 0 && recentEnd > recentStart, '无法提取 loadRecent 测试段');
const elements = {};
function recentNode(){
  return {
    children: [],
    innerHTML: '',
    insertBefore(node, reference){
      const index = reference ? this.children.indexOf(reference) : -1;
      if(index >= 0) this.children.splice(index, 0, node);
      else this.children.push(node);
    },
    removeChild(node){ this.children = this.children.filter(x => x !== node); },
  };
}
elements.recentList = recentNode();
elements.recentMeta = recentNode();
let cnResolve;
const context = {
  console,
  $: id => elements[id],
  document: {
    getElementById: id => elements[id],
    createElement: () => recentNode(),
  },
  usageScopeRealm: () => context.realm,
  api: path => {
    if(path.includes('realm=cn')) return new Promise(resolve => { cnResolve = resolve; });
    return Promise.resolve({revision:'all', total:1, rows:[{model:'all-model',outcome:'completed'}]});
  },
  fmtCompact: String,
  esc: String,
  recentStamp: String,
  nicknameOf: () => '',
};
context.realm = 'cn';
vm.createContext(context);
vm.runInContext(html.slice(recentStart, recentEnd), context);
(async () => {
  const slow = context.loadRecent();
  await Promise.resolve();
  context.realm = 'all';
  await context.loadRecent();
  cnResolve({revision:'cn', total:1, rows:[{model:'cn-model',outcome:'completed'}]});
  await slow;
  const finalModel = vm.runInContext('recentListRows[0] && recentListRows[0].model', context);
  assert.strictEqual(finalModel, 'all-model');
  check(elements.recentList.children.map(node => node.innerHTML).join('').includes('all-model'),
    '慢国内版响应覆盖了已完成的全部筛选');
})().catch(err => { console.error(err); process.exitCode = 1; });

check(/id="setRealmFallbackChain"/.test(html) && /id="setRealmFallbackKeyRealm"/.test(html),
  '互备链与 Key 语义没有设置控件');
check(/id="setCodeartsPricingEstimate"/.test(html) && /id="statsModelAliasRows"/.test(html),
  'CodeArts 估价与统计归并缺少设置控件');
check(/stats_model_aliases:\s*aliases/.test(html) && /codearts_pricing_estimate:\s*estimate/.test(html),
  '统计设置保存没有提交新键');
check(/realm_fallback_chain:\s*chain/.test(html) && /realm_fallback_key_realm:\s*keyRealm/.test(html),
  '互备设置保存没有提交新键');
console.log('PASS', n, 'checks');

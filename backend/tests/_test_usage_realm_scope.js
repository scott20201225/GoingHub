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
console.log('PASS', n, 'checks');

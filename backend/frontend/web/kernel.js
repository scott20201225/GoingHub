// The launcher and saved preferences can disagree with the active listener.
function gatewayActiveEngine(status){
  if(!status || (status.state && status.state!=='running')) return null;
  const rt=status.runtime;
  if(rt?.ok!==true || rt.draining) return null;
  return ['go','python'].includes(rt.active_engine) ? rt.active_engine : null;
}

// Panel-only telemetry. Poll only while this settings group is visible.
(function kernelSettings(){
  const el = id => document.getElementById('kernel'+id);
  const panel = el('Panel');
  if(!panel || typeof MutationObserver !== 'function' || !panel.querySelectorAll) return;
  const radios = Array.from(panel.querySelectorAll('input[name="kernelMode"]'));
  if(!radios.length) return;
  const modes = {python:'Python 经典',native:'Go 原生'};
  const protocols = {chat:'Chat',responses:'Responses',messages:'Messages'};
  const reasons = {
    missing_go:'未检测到 Go 内核，请先安装与本版本匹配的网关程序。',
    requires_sqlite:'原生模式需要 SQLite 主账本。请先在系统与维护中转换用量数据。',
    overridden:'启动参数或环境变量已指定内核，请在启动配置中修改。',
    stale:'设置已变更，请刷新后重试。',
    legacy_mode:'旧版兼容模式已移除，当前使用 Python。如需启用 Go，请选择 Go 原生。',
    go_failed:'Go 启动失败或异常退出，已切回 Python。请查看运行日志。',
    drain_timeout:'等待超过 30 秒，已取消切换。现有请求继续运行。',
    unresolved:'存在未决账单，请先核对账本。新的原生请求已暂停。'
  };
  const labels = {route_disabled:'未启用原生路由',other_route:'其他兼容入口',request_shape:'请求格式',unsupported_route:'兼容子路径',
    content_type:'内容类型',headers:'请求头',invalid_json:'JSON 格式',request_id:'请求编号',frame_limit:'控制帧过大',python_delegate:'Python 兼容策略'};
  const text = (id,value) => {if(el(id).textContent!==value) el(id).textContent=value;};
  const fmt = v => Number.isFinite(v) ? v.toLocaleString() : '—';
  const ratio = (n,total) => Number.isFinite(n) && Number.isFinite(total) && total>0 ? (100*n/total).toFixed(1)+'%' : '—';
  const ms = v => Number.isFinite(v) ? fmt(v)+' ms' : '—';
  function showMode(id,mode,routes){
    text(id,tr(modes[mode] || '—'));
    const target=id+'Routes';
    el(target).hidden=mode!=='native';
    const names=Array.isArray(routes) ? Object.keys(protocols).filter(k=>routes.includes(k)).map(k=>protocols[k]) : null;
    text(target,mode!=='native' ? '' : !names ? '—' : names.join(' · ') || tr('未启用原生协议'));
  }
  function tr(msg){
    const i = window.WB_I18N;
    return !i ? msg : i.current()==='en' ? i.translate(msg) : i.current()==='zh-Hant' ? i.translateHant(msg) : msg;
  }
  function node(tag, value){
    const n = document.createElement(tag);
    n.textContent = value;
    return n;
  }
  function grid(id,items){
    el(id).replaceChildren(...items.map(([key,val,alert])=>{
      const div=document.createElement('div');
      if(alert) div.dataset.alert='1';
      div.append(node('span',tr(key)),node('strong',val));
      return div;
    }));
  }
  function row(values){
    const r=document.createElement('tr');
    for(const value of values) r.appendChild(node('td',value));
    return r;
  }
  let data=null, dirty=false, reading=false, switching=false, submitting=false, until=0, timer=0, stale=false;
  let testing=false, managed=false, restarting=null, message='', actionError=false;
  let unresolvedMsg='', unresolvedError=false;
  const clearDoneMsgs=new Set(['已核销未决账单并解除锁定。','已清除待核对记录。']);
  const reviewMsgs=new Set(['正在清除待核对记录…','已清除待核对记录。','清除待核对记录失败，请检查运行日志。']);
  const upgradeReasons = new Map([
    ['ready','已通过 Go 启动检查。'],
    ['legacy','请先备份，再到用量存储将旧账本转换为 SQLite。'],
    ['missing_go','未找到匹配的 Go 程序。'],
    ['settings','请检查已保存的网关设置。'],
    ['auth','请检查 API 密钥和访问权限。'],
    ['accounts','请检查账号状态及可用额度。'],
    ['providers','当前供应商配置暂不支持 Go。'],
    ['media','当前媒体配置暂不支持 Go。'],
    ['policy','请检查调度策略和模型权限。'],
    ['restore','请先完成数据恢复。'],
    ['rollback','已选择回退到 Python。'],
    ['default_python','新装默认使用 Python 经典内核，可随时切换至 Go。'],
    ['forced','启动配置已指定内核。'],
    ['empty','尚未完成初始配置。']
  ]);
  const manualRestart='已保存。请手动重启容器或启动器使设置生效。';
  let upgrade=null, upgradeMessage='', upgradeError=false, draining=false;
  function upgradeFeedback(value,failed=false){
    upgradeMessage=value;
    upgradeError=failed;
    text('UpgradeStatus',tr(value));
    el('UpgradeStatus').dataset.error=failed?'1':'0';
  }
  function canUseGo(){
    return upgrade?.mode==='python' && upgrade.locked===false &&
      ['ready','rollback','default_python'].includes(upgrade.reason);
  }
  function showUpgrade(u){
    upgrade=u?.enabled===true ? u : null;
    el('Upgrade').hidden=!upgrade;
    if(!upgrade){
      upgradeMessage='';
      upgradeError=false;
      return;
    }
    dirty=false;
    text('UpgradeNext',u.next==='go'?'Go':u.next==='python'?'Python':'—');
    text('UpgradeBackup',u.backup || tr('暂无备份'));
    text('UpgradeReason',tr(upgradeReasons.get(u.reason) || '暂时无法确认 Go 启动条件。'));
    el('UpgradeReason').dataset.warn=['ready','rollback'].includes(u.reason)?'0':'1';
    el('UpgradeLock').hidden=!u.locked;
    el('UpgradeLegacy').hidden=u.reason!=='legacy';
    el('Rollback').hidden=u.mode!=='go';
    el('SwitchGo').hidden=u.mode!=='python';
    const pending=u.mode!==u.next && (u.mode==='go' || canUseGo());
    upgradeFeedback(upgradeMessage || (pending ? manualRestart : ''),upgradeError);
  }
  async function chooseEngine(engine){
    const rollback=engine==='python';
    if(!upgrade || upgrade.locked!==false || draining || submitting || reading || testing || restarting || stale ||
       (rollback ? upgrade.mode!=='go' : !canUseGo())) return;
    const question=rollback?'确定回退到 Python？网关会停止接收新请求，等待在途请求完成后自动重启。请先保存其他修改。':
      '确定下次启动使用 Go？保存后需手动重启容器或启动器。';
    if(!(await (typeof window.wbConfirm==='function'?window.wbConfirm(tr(question)+'\n\n'+tr('切换沿用当前账本，不会用备份覆盖历史记录。')):confirm(tr(question)+'\n\n'+tr('切换沿用当前账本，不会用备份覆盖历史记录。'))))) return;
    submitting=true;
    clearTimeout(timer);
    controls();
    upgradeFeedback('正在保存启动选择…');
    try{
      const result=await postJSON('/settings/gateway/next-engine',{engine});
      if(result?.ok!==true) throw new Error('engine selection failed');
      if(rollback && result.switching===true && result.restart_required===false){
        draining=true;
        upgradeFeedback('正在自动回退到 Python。页面将在数秒后刷新，请重新登录。');
        setTimeout(()=>{panelClearToken(); window.location.reload();},5000);
      }else if(result.restart_required===true){
        upgradeFeedback(manualRestart);
      }else throw new Error('unknown engine response');
      // Keep the confirmed selection when a language change redraws this snapshot.
      upgrade.next=engine;
      text('UpgradeNext',rollback?'Python':'Go');
    }catch{
      upgradeFeedback('无法确认切换结果，请刷新检查下次启动设置。',true);
    }finally{
      submitting=false;
      controls();
      if(!draining) schedule();
    }
  }
  el('Rollback').onclick=()=>chooseEngine('python');
  el('SwitchGo').onclick=()=>chooseEngine('go');
  el('UpgradeLegacy').onclick=()=>{
    if(document.documentElement.dataset.ui==='next') window.nextSettingsGroup('system',null,{noScroll:true});
    else filterSettingsCategory('system');
    requestAnimationFrame(()=>{
      const section=document.getElementById('usageDbSection');
      section.scrollIntoView({block:'center'});
      const title=section.querySelector('h2');
      title.tabIndex=-1;
      title.focus({preventScroll:true});
    });
  };
  function feedback(value, failed=false){
    message=value;
    actionError=failed;
    text('ManagedStatus',tr(value || 'Go 管理面板进程。重启面板不会重启 Go 主程序。'));
    el('ManagedStatus').dataset.warn=failed?'1':'0';
  }
  function panelStatus(d,rt){
    // A failed status lookup must not temporarily unlock the old switcher.
    managed=rt.managed_panel===true || (managed && !rt.ok && rt.managed_panel==null);
    for(const id of ['Managed','PanelBox','RestartBox','GoPid']) el(id).hidden=!managed;
    for(const id of ['Modes','SwitchActions','SavedBox']) el(id).hidden=managed || !!upgrade;
    el('UptimeBox').hidden=managed;
    el('Panel').classList.toggle('kp-upgrade-only',!!upgrade && !managed);
    if(!managed){
      restarting=null;
      message='';
      actionError=false;
      return;
    }
    dirty=false;
    const pid=rt.panel_pid;
    const healthy=rt.panel_healthy;
    const goPid=d.processes?.go?.pid;
    text('GoPid',goPid>0?'PID '+goPid:'—');
    text('PanelPid',pid>0?'PID '+pid:'—');
    text('PanelRestarts',fmt(rt.panel_restarts));
    text('PanelHealth',healthy===true?tr('面板正常'):healthy===false?tr('面板异常'):'—');
    if(typeof healthy==='boolean') el('PanelHealth').dataset.health=String(healthy);
    else delete el('PanelHealth').dataset.health;
    if(restarting){
      const replaced=pid>0 && restarting.pid>0 && pid!==restarting.pid;
      if(healthy && (replaced || rt.panel_restarts>restarting.count)){
        restarting=null;
        feedback('管理面板已重启。');
      }else if(Date.now()>=restarting.until){
        restarting=null;
        feedback('无法确认面板已恢复，请刷新状态或重新登录。',true);
      }
    }
    feedback(message,actionError);
  }
  const policies=createGoPolicies(el,tr,text,async changes=>{
    if(submitting || reading || !Object.keys(changes).length) return;
    submitting=true;
    clearTimeout(timer);
    controls();
    try{
      const result=await postJSON('/settings/save',changes);
      const ok=result?.ok===true && Object.keys(changes).every(k=>result[k]===changes[k]);
      if(ok) Object.assign(data.go_options,changes);
      policies.finish(ok,result?.policy_pending);
    }catch{
      policies.finish(false);
    }finally{
      submitting=false;
      controls();
      refresh();
    }
  });
  const selftest=createKernelSelftest(value=>{testing=value;controls();});
  function visible(){
    return !document.hidden && !panel.hidden && panel.getClientRects().length && PANEL_READY && !GATEWAY_DOWN;
  }
  function controls(){
    const busy=!data || draining || switching || submitting || stale || !!restarting;
    policies.lock(busy || testing,reading);
    selftest.block(busy || (managed && (!data.runtime?.ok || data.runtime.panel_healthy===false)));
    el('RestartPanel').disabled=el('Reload').disabled=!managed || busy || testing || reading || !data.runtime?.ok;
    const hasUnresolved=(data?.ledger?.unresolved ?? data?.runtime?.unresolved)>0;
    const hasReview=Number(data?.go_usage_review||0)>0;
    el('ClearUnresolved').disabled=busy || testing || reading || !(hasUnresolved || hasReview);
    el('Rollback').disabled=busy || reading || testing || upgrade?.mode!=='go' || upgrade.locked!==false;
    el('SwitchGo').disabled=busy || reading || testing || !canUseGo();
    el('UpgradeLegacy').disabled=busy || testing;
    const locked=managed || !!upgrade || testing || busy || !!data.override;
    el('Modes').disabled=locked;
    const choice=radios.find(r=>r.checked);
    const blocked=locked || reading || !choice || choice.disabled;
    el('Apply').disabled=blocked;
    el('Save').disabled=blocked || !dirty;
    el('Refresh').disabled=reading || submitting || draining;
    text('Apply',tr(data && choice && choice.value===data.running ? '保存并重启内核' : '保存并切换'));
  }
  function render(d){
    const rt=d.runtime||{}, live=d.live||{}, ledger=d.ledger||{};
    const changed=data && d.generation!==data.generation;
    data=d;
    showUpgrade(d.upgrade);
    panelStatus(d,rt);
    policies.render(d);
    if(changed && dirty){ stale=true; }
    if(!dirty){
      for(const r of radios) r.checked=r.value===d.saved?.mode;
      el('Fallback').checked=d.fallback;
    }
    el('Fallback').disabled=managed || !!upgrade || !!d.fallback_override;
    for(const r of radios) r.disabled=managed || !!upgrade || r.value!=='python' && (!d.go_available || (r.value==='native' && (!d.sqlite || !!ledger.unresolved)));
    const warnings=[];
    const unresolved=ledger.unresolved ?? rt.unresolved;
    const blocked=rt.blocked || rt.deep_blocked || unresolved>0;
    if(!managed && !upgrade){
      if(d.override) warnings.push(reasons.overridden);
      if(d.reason && reasons[d.reason]) warnings.push(reasons[d.reason]);
      if(!d.go_available) warnings.push(reasons.missing_go);
      if(d.pending) warnings.push('已保存的配置与当前运行内核不同。');
      if(d.fallback_override) warnings.push('自动回退由环境变量控制。');
    }
    if(!upgrade && (managed || d.go_available) && d.sqlite===false) warnings.push(reasons.requires_sqlite);
    if(unresolved>0) warnings.push(reasons.unresolved);
    else if(blocked) warnings.push(managed?'Go 已暂停接收请求，请检查调度配置和用量账本。':'结算异常，原生请求已暂停。请检查数据库和运行日志。');
    if(d.go_usage_review>0) warnings.push('上游中断且未返回用量，部分额度仍被预留。请核对最近请求。');
    if(stale) warnings.push(reasons.stale);
    el('Notice').hidden=!warnings.length;
    text('Notice',[...new Set(warnings)].map(tr).join('\n'));
    const hasUnresolved=unresolved>0;
    const hasReview=Number(d.go_usage_review||0)>0;
    if(hasUnresolved || hasReview){
      if(clearDoneMsgs.has(unresolvedMsg)) unresolvedMsg='';
    }else if(!unresolvedError && unresolvedMsg && !clearDoneMsgs.has(unresolvedMsg)){
      unresolvedMsg='';
    }
    el('UnresolvedBar').hidden=!hasUnresolved && !hasReview && !unresolvedMsg;
    const reviewOnly=!hasUnresolved && (hasReview || reviewMsgs.has(unresolvedMsg));
    text('ClearUnresolved',tr(reviewOnly?'清除待核对记录':'核销未决账单并解锁'));
    const defaultUnresolvedText=hasUnresolved?'存在未决账单时请先核对账本与最近请求，确认后可解除暂停锁。':hasReview?'存在用量待核对记录，核对最近请求后可一键清除以释放预留额度。':'';
    text('UnresolvedStatus',tr(unresolvedMsg || defaultUnresolvedText));
    el('UnresolvedStatus').dataset.warn=(unresolvedError || hasUnresolved)?'1':'0';
    const state=!rt.ok?'连接异常':blocked?(managed && !unresolved?'请求已暂停':'结算异常'):
      managed && rt.panel_healthy===false?'面板异常':'运行中';
    text('State',tr(state));
    el('State').dataset.warn=state==='运行中'?'0':'1';
    const activeRoutes=d.routes ?? rt.native_routes;
    const engine=gatewayActiveEngine(d);
    showMode('Running',engine==='go'?'native':engine,activeRoutes);
    if(managed && engine==='go') text('Running',tr('Go 主程序'));
    showMode('Saved',d.saved?.mode,d.saved?.routes);
    text('Store',d.sqlite?'SQLite':d.sqlite===false?'JSONL':'—');
    text('Uptime',Math.floor(d.uptime_s/3600)+'h '+Math.floor(d.uptime_s%3600/60)+'m '+d.uptime_s%60+'s');
    text('Updated',new Date().toLocaleTimeString());
    text('Hint',tr(dirty?'修改尚未保存':'切换时最多等待 30 秒，让在途请求完成。'));
    // A null live count means the Go snapshot was unavailable, never zero.
    const active='active_chats' in live ? live.active_chats : rt.deep_chat_active ?? rt.deep_active;
    const queued='queued_chats' in live ? live.queued_chats : rt.deep_queued;
    const limit='chat_limit' in live ? live.chat_limit : rt.deep_chat_limit;
    const reuse=ratio(rt.connections_reused,Number.isFinite(rt.connections_new)?rt.connections_new+rt.connections_reused:null);
    const transport=[['Go 协程',fmt(rt.goroutines)],['连接复用率',reuse]];
    grid('Live',[['对话并发',fmt(active)+' / '+fmt(limit)],['排队中',fmt(queued)],
                 ['可用账号',fmt(live.ready_accounts)],['账号池容量',live.account_capacity===null?tr('不限'):fmt(live.account_capacity)],
                 ...((managed || rt.independent)?[['Go 独立结算',fmt(rt.deep_settled)]]:[]),
                 ['待结算',fmt(ledger.pending ?? rt.pending_settlements)],['未决账单',fmt(unresolved),unresolved>0],
                 ['用量待核对',fmt(d.go_usage_review),d.go_usage_review>0],
                 ...(rt.ok && rt.active_engine==='go' ? [['Go 出站请求',fmt(rt.outbound_calls)],
                   ['Go 出站错误',fmt(rt.outbound_errors),rt.outbound_errors>0]]:[]),
                 ['结算失败',fmt(rt.settlement_failures),rt.settlement_failures>0],
                 ['最近一分钟请求',fmt(live.rpm)],['最近一分钟 Token',fmt(live.tpm)],
                 ...(managed?transport:[]),['等待转发',fmt(rt.queued)],['Python 在途请求',fmt(d.requests)]]);
    const rows=[];
    for(const engine of managed?['go','python']:['python','go']){
      const sample=d.processes?.[engine];
      if(!sample && !managed) continue;
      // Never show the old worker's resource counters against a replacement PID.
      const pid=managed && engine==='python' ? rt.panel_pid : sample?.pid;
      const p=pid>0 && sample?.pid===pid ? sample : {};
      rows.push(row([(engine==='go'?'Go':'Python')+' · '+(pid>0?pid:'—'),
                     Number.isFinite(p.cpu_pct)?p.cpu_pct.toFixed(1)+'%':'—',
                     Number.isFinite(p.rss_bytes)?(p.rss_bytes/1048576).toFixed(1)+' MiB':'—',
                     fmt(p.threads),fmt(p.connections)]));
    }
    el('Processes').replaceChildren(...rows);
    text('Build',[d.python_version,rt.go_version && 'Go '+rt.go_version,tr('CPU 按单核计算')].filter(Boolean).join('   /   '));
    el('Forwarding').hidden=!managed && d.running!=='native';
    if(!el('Forwarding').hidden){
      grid('Outbound',[['转发中',fmt(rt.outbound_active)],['累计转发',fmt(rt.outbound_calls)],
                       ['转发错误',fmt(rt.outbound_errors),rt.outbound_errors>0]]);
    }
    el('Routes').hidden=!rt.hits;
    if(rt.hits){
      const h=rt.hits;
      // The Go ingress includes this panel GET in its own snapshot.
      const inflight=rt.inflight ?? rt.in_flight;
      grid('Metrics',[['在途请求',fmt(Number.isFinite(inflight)?Math.max(0,inflight-1):null)],
                      ...(managed?[]:[transport[0]]),['原生尝试次数',fmt(rt.native_attempts)],
                      ...(managed?[]:[transport[1]]),
                      ['IPC 调用',fmt(rt.ipc_calls)],['平均 IPC 耗时',ms(rt.ipc_latency_ms)],
                      ['最长 IPC 耗时',ms(rt.ipc_latency_max_ms)],['IPC 异常',fmt(rt.ipc_errors),rt.ipc_errors>0],
                      ['平均授权与调度',ms(rt.prepare_ms)],['平均结算',ms(rt.finish_ms)]]);
      el('Hits').replaceChildren(...[...Object.keys(protocols),'other'].map(key=>{
        const n=h.native?.[key], c=h.delegate?.[key];
        const state=key==='other'||!Array.isArray(activeRoutes)?'—':tr(activeRoutes.includes(key)?'原生已开启':'原生未开启');
        return row([protocols[key]||tr('其他入口'),state,fmt(n),fmt(c),fmt(h.rejected?.[key]),ratio(n,Number.isFinite(c)?n+c:null)]);
      }));
      const chips=[];
      for(const [key,v] of Object.entries(rt.fallback_reasons||{})){
        if(v) chips.push(node('span',tr(labels[key]||key)+' · '+fmt(v)));
      }
      for(const [key,v] of Object.entries(rt.transport_errors||{})){
        if(v) chips.push(node('span',tr('传输异常')+' · '+key+' × '+fmt(v)));
      }
      el('Reasons').replaceChildren(...chips);
    }
  }
  function schedule(){
    clearTimeout(timer);
    if(visible() || switching) timer=setTimeout(refresh,switching || restarting?1000:5000);
  }
  async function refresh(){
    if(draining || reading || submitting || (!visible() && !switching)) return;
    reading=true;
    controls();
    try{
      const d=await getJSON('/settings/gateway');
      switching=false;
      if((managed || upgrade) && !dirty) stale=false;
      render(d);
    }catch(err){
      if(switching && Date.now()<until) return;
      if(restarting){
        if(Date.now()<restarting.until && PANEL_READY) return;
        restarting=null;
        feedback('无法确认面板已恢复，请刷新状态或重新登录。',true);
      }
      switching=false;
      stale=true;
      if(data) policies.render({...data,runtime:{}});
      text('State',tr('连接异常'));
      el('State').dataset.warn='1';
      text('Hint',tr('暂时无法读取内核状态，请刷新重试。'));
    }finally{reading=false;controls();schedule();}
  }
  async function manage(restart){
    if(!managed || el(restart?'RestartPanel':'Reload').disabled) return;
    const msg=tr(restart?'确定重启 Python 管理面板？面板会短暂断开，可能需要重新登录。':'确定让 Go 重新读取已保存的账号和调度配置？');
    if(!(await (typeof window.wbConfirm==='function'?window.wbConfirm(msg):confirm(msg)))) return;
    submitting=true;
    clearTimeout(timer);
    controls();
    feedback(restart?'正在等待管理面板恢复…':'正在重新加载配置…');
    try{
      const result=await postJSON(restart?'/settings/gateway/restart-panel':'/settings/gateway/reload',{});
      if(!result?.ok) throw new Error('operation failed');
      if(restart){
        restarting={pid:data.runtime.panel_pid,count:data.runtime.panel_restarts,until:Date.now()+45000};
      }else feedback('Go 已重新加载配置。');
    }catch{
      feedback(restart?'无法确认面板已恢复，请刷新状态或重新登录。':'重新加载失败，请检查配置和运行日志。',true);
    }finally{
      submitting=false;
      controls();
      if(restarting) schedule(); else refresh();
    }
  }
  el('RestartPanel').onclick=()=>manage(true);
  el('Reload').onclick=()=>manage(false);
  el('ClearUnresolved').onclick=async ()=>{
    if(submitting || testing || reading || el('ClearUnresolved').disabled) return;
    const hasUnresolved=(data?.ledger?.unresolved ?? data?.runtime?.unresolved)>0;
    const reviewOnly=!hasUnresolved && Number(data?.go_usage_review||0)>0;
    const msg=tr(reviewOnly?'确定清除用量待核对记录并释放预留额度？请先核对最近请求。':'确定核销未决账单并恢复 Go 原生请求？请先确认账本与最近请求。');
    if(!(await (typeof window.wbConfirm==='function'?window.wbConfirm(msg):confirm(msg)))) return;
    submitting=true;
    clearTimeout(timer);
    unresolvedError=false;
    unresolvedMsg=reviewOnly?'正在清除待核对记录…':'正在核销未决账单…';
    text('UnresolvedStatus',tr(unresolvedMsg));
    el('UnresolvedStatus').dataset.warn='0';
    controls();
    try{
      const result=await postJSON('/settings/gateway/clear-unresolved',{});
      if(!result?.ok) throw new Error('clear failed');
      unresolvedError=false;
      unresolvedMsg=reviewOnly?'已清除待核对记录。':'已核销未决账单并解除锁定。';
    }catch{
      unresolvedError=true;
      unresolvedMsg=reviewOnly?'清除待核对记录失败，请检查运行日志。':'核销未决账单失败，请检查运行日志。';
    }finally{
      submitting=false;
      controls();
      refresh();
    }
  };
  async function save(apply){
    if(upgrade || managed || testing || !data || submitting || switching || stale) return;
    if(apply && !(await (typeof window.wbConfirm==='function'?window.wbConfirm(tr('确定重启网关内核？切换期间暂不接收新请求，超时后保留当前内核。')):confirm(tr('确定重启网关内核？切换期间暂不接收新请求，超时后保留当前内核。'))))) return;
    submitting=true;
    clearTimeout(timer);
    controls();
    try{
      const result=await postJSON('/settings/gateway',{mode:radios.find(r=>r.checked).value,
        fallback:el('Fallback').checked, generation:data.generation, apply});
      dirty=false;
      switching=result.switching;
      if(switching){
        until=Date.now()+50000;
        text('State',tr('切换中'));
        text('Hint',tr('正在等待在途请求完成，切换后将自动重新连接。'));
      }else{toast(tr('内核配置已保存'),'ok');}
    }catch(e){
      toast(tr(reasons[e.message] || '保存失败，请刷新后重试。'),'bad');
    }finally{
      submitting=false;
      controls();
      if(switching) schedule(); else refresh();
    }
  }
  el('Modes').addEventListener('change',()=>{dirty=true;text('Hint',tr('修改尚未保存'));controls();});
  el('Refresh').onclick=()=>{dirty=false;stale=false;upgradeMessage='';upgradeError=false;unresolvedMsg='';unresolvedError=false;refresh();};
  el('Save').onclick=()=>save(false);
  el('Apply').onclick=()=>save(true);
  let wasVisible=false;
  const wake=()=>{
    const nowVisible=visible();
    if(nowVisible){
      if(!wasVisible){
        wasVisible=true;
        refresh();
      }
    }else{
      wasVisible=false;
      if(!switching) clearTimeout(timer);
    }
  };
  document.addEventListener('visibilitychange',wake);
  const observer=new MutationObserver(wake);
  for(const target of [panel,document.getElementById('pageSettings')]){
    observer.observe(target,{attributes:true,attributeFilter:['hidden','class','style']});
  }
  new MutationObserver(()=>{
    if(data && !switching && !stale){render(data);controls();}
  }).observe(document.documentElement,{attributes:true,attributeFilter:['data-lang']});
  window.addEventListener('load',wake);
  setTimeout(wake,500);
})();

// Unified first-login upgrade and gateway engine wizard.
(function installGatewayWizard(){
  const dialog = document.getElementById('gatewayWizard');
  const el = name => document.getElementById('gw'+name);
  const review = el('Review');
  if(!dialog?.showModal || !review || typeof MutationObserver !== 'function') return;

  const words = {
    review:['重新打开升级与内核向导','重新開啟升級與核心精靈','Open upgrade & engine wizard'],
    badgeSelect:['升级与内核向导','升級與核心精靈','Upgrade & engine wizard'],
    badgeRunning:['正在升级，请保持页面打开','正在升級，請保持頁面開啟','Upgrading • keep this page open'],
    badgeDone:['升级报告','升級報告','Upgrade report'],
    badgeFailed:['升级未完成','升級未完成','Upgrade failed'],
    titleHub:['欢迎升级 WorkBuddy2API-Hub','歡迎升級 WorkBuddy2API-Hub','Welcome to WorkBuddy2API-Hub'],
    titleGo:['欢迎升级 WorkBuddy2API-Hub-go','歡迎升級 WorkBuddy2API-Hub-go','Welcome to WorkBuddy2API-Hub-go'],
    titleRunning:['正在备份并迁移数据','正在備份並遷移資料','Backing up and migrating data'],
    titleDone:['升级完成','升級完成','Upgrade complete'],
    titleFailed:['升级未完成','升級未完成','Upgrade failed'],
    infoSelect:['已检测到您的历史运行环境，请选择要使用的网关内核。后续可在「设置 → 网关内核」随时切换。',
      '已偵測到您的歷史執行環境，請選擇要使用的閘道核心。後續可在「設定 → 閘道核心」隨時切換。',
      'Your existing environment has been detected. Choose your gateway engine below; you can switch anytime in Settings.'],
    infoRunning:['正在等待在途请求结束并执行迁移，完成后页面将自动重新连接。',
      '正在等待進行中的請求結束並執行遷移，完成後頁面將自動重新連線。',
      'Draining active requests and migrating data. The page will reconnect automatically when done.'],
    infoDone:['以下检查项已完成确认，您可以立即开始使用。',
      '以下檢查項目已完成確認，您可以立即開始使用。',
      'All checks have completed. Review the summary below to continue.'],
    infoFailed:['原历史数据与配置已保留，未发生覆盖。您可以重试，或继续使用 Python 内核。',
      '原歷史資料與設定已保留，未發生覆寫。您可以重試，或繼續使用 Python 核心。',
      'Your original history and settings are intact. Retry the check or continue using Python.'],
    lblEngine:['当前内核','目前核心','Current engine'],
    lblStorage:['数据存储','資料儲存','Storage'],
    lblAccounts:['账号数量','帳號數量','Accounts'],
    lblRequests:['历史请求','歷史請求','Requests'],
    lblConverted:['数据转换','資料轉換','Conversion'],
    pyEngine:['Python 经典内核','Python 經典核心','Python classic'],
    goEngine:['Go 原生内核','Go 原生核心','Go native'],
    emptyStorage:['无历史数据','無歷史資料','No history'],
    convDone:['已完成','已完成','Completed'],
    convNone:['无需转换','無需轉換','Not needed'],
    convPending:['尚未完成','尚未完成','Pending'],
    recommended:['推荐','推薦','Recommended'],
    pyBadgeHub:['稳定 · 推荐','穩定 · 推薦','Stable · Recommended'],
    goBadgeHub:['性能好','效能佳','High performance'],
    pyBulletsHub:[
      '成熟稳定，兼容性最佳，支持智能多进程与多线程调度',
      '兼容现有 JSONL 与 SQLite 数据格式',
      '本项目持续维护'
    ],
    pyBulletsHubHant:[
      '成熟穩定，相容性最佳，支援智慧多程序與多執行緒排程',
      '相容現有 JSONL 與 SQLite 資料格式',
      '本專案持續維護'
    ],
    pyBulletsHubEn:[
      'Mature and stable with broad compatibility; smart multi-process & multi-thread workers',
      'Supports both JSONL and SQLite storage',
      'Actively maintained in this repository'
    ],
    pyBulletsGo:[
      '兼容现有 JSONL 与 SQLite 数据格式',
      '出现 Go 兼容问题时可随时切换使用',
      '后续 Python 特性更新由 WorkBuddy2API-Hub 主项目提供'
    ],
    pyBulletsGoHant:[
      '相容現有 JSONL 與 SQLite 資料格式',
      '遇到 Go 相容問題時可隨時切換使用',
      '後續 Python 特性更新由 WorkBuddy2API-Hub 主專案提供'
    ],
    pyBulletsGoEn:[
      'Compatible with JSONL and SQLite storage',
      'Fallback option if Go encounters compatibility issues',
      'Python features maintained at WorkBuddy2API-Hub'
    ],
    goBulletsBase:[
      '高性能 Go 原生并发网关，并发性能更好、内存占用更低',
      '仍可能存在少量 Bug，整体稳定性不如 Python 内核',
      '需要使用 SQLite 数据存储（可自动备份并转换），可随时切回 Python'
    ],
    goBulletsBaseHant:[
      '高效能 Go 原生並發閘道，並發效能更佳、記憶體佔用更低',
      '仍可能存在少量 Bug，整體穩定性不如 Python 核心',
      '需要使用 SQLite 資料儲存（可自動備份並轉換），可隨時切回 Python'
    ],
    goBulletsBaseEn:[
      'High-concurrency Go native gateway with lower memory usage',
      'May still have minor bugs; overall stability is below Python classic',
      'Requires SQLite storage (auto backup & conversion); switch back to Python anytime'
    ],
    goBulletsRepo:[
      '高性能 Go 原生并发网关',
      '需要使用 SQLite 数据存储（可自动备份并转换）',
      '本仓库（WorkBuddy2API-Hub-go）核心维护'
    ],
    goBulletsRepoHant:[
      '高效能 Go 原生並發閘道',
      '需要使用 SQLite 資料儲存（可自動備份並轉換）',
      '本儲存庫（WorkBuddy2API-Hub-go）核心維護'
    ],
    goBulletsRepoEn:[
      'High-concurrency Go native gateway',
      'Requires SQLite storage (automatic backup & conversion)',
      'Core engine maintained in this repository'
    ],
    hubLink:['查看 WorkBuddy2API-Hub 主项目 ↗','查看 WorkBuddy2API-Hub 主專案 ↗','View WorkBuddy2API-Hub ↗'],
    goLink:['查看 WorkBuddy2API-Hub-go 项目 ↗','查看 WorkBuddy2API-Hub-go 專案 ↗','View WorkBuddy2API-Hub-go ↗'],
    usePython:['使用 Python 内核','使用 Python 核心','Use Python engine'],
    keepPythonBtn:['继续使用 Python 内核','繼續使用 Python 核心','Keep Python engine'],
    useGo:['使用 Go 内核','使用 Go 核心','Use Go engine'],
    keepGoBtn:['继续使用 Go 内核','繼續使用 Go 核心','Keep Go engine'],
    convertGo:['转换并启用 Go','轉換並啟用 Go','Convert & enable Go'],
    storageTitle:['选择 Python 内核的用量存储方式','選擇 Python 核心的用量儲存方式','Choose storage format for Python'],
    storageHintUnified:['检测到现有 JSONL 历史记录。Python 内核可直接沿用 JSONL，也可在此一并备份并转为 SQLite（不可重复转换）。',
      '偵測到現有 JSONL 歷史紀錄。Python 核心可直接沿用 JSONL，也可在此一併備份並轉為 SQLite（不可重複轉換）。',
      'Existing JSONL history found. Python can keep JSONL directly, or back up and convert to SQLite once.'],
    storageHintDirect:['检测到现有 JSONL 历史记录。可直接沿用 JSONL；若选择转为 SQLite，将在下次重启时执行转换。',
      '偵測到現有 JSONL 歷史紀錄。可直接沿用 JSONL；若選擇轉為 SQLite，將在下次重啟時執行轉換。',
      'Existing JSONL history found. Keep JSONL now, or schedule SQLite conversion for the next restart.'],
    storageBack:['上一步','上一步','Back'],
    keepJsonl:['继续使用 JSONL','繼續使用 JSONL','Keep JSONL'],
    convertPy:['备份并转为 SQLite','備份並轉為 SQLite','Convert to SQLite'],
    backup:['备份文件','備份檔案','Backup archive'],
    checkEngine:['✓ 内核选择完成','✓ 核心選擇完成','✓ Engine selection saved'],
    checkBackup:['✓ 原始数据备份完成','✓ 原始資料備份完成','✓ Original data backed up'],
    checkConvert:['✓ SQLite 转换完成','✓ SQLite 轉換完成','✓ SQLite conversion complete'],
    checkRequests:['✓ 历史请求数量校验通过','✓ 歷史請求數量校驗通過','✓ Request count verified'],
    checkTokens:['✓ Token 数量校验通过','✓ Token 數量校驗通過','✓ Token total verified'],
    checkCredit:['✓ 积分总额校验通过','✓ 點數總額校驗通過','✓ Credit total verified'],
    checkKeepJsonl:['✓ 已确认保留原有 JSONL 存储，后续不再重复提示','✓ 已確認保留原有 JSONL 儲存，後續不再重複提示','✓ Confirmed keeping JSONL storage without further prompts'],
    checkSqliteReady:['✓ 已确认沿用现有 SQLite 账本，未重复转换','✓ 已確認沿用現有 SQLite 帳本，未重複轉換','✓ Confirmed existing SQLite ledger without re-conversion'],
    checkPendingSqlite:['⏳ 重启网关后将自动把 JSONL 转换为 SQLite','⏳ 重啟閘道後將自動把 JSONL 轉換為 SQLite','⏳ JSONL will be converted to SQLite on next restart'],
    restartUnified:['配置已保存，请重启网关使其生效。','設定已儲存，請重啟閘道使其生效。','Choice saved. Restart your gateway or container to apply it.'],
    restartDirect:['升级选择已保存，请重启网关完成后续步骤。','升級選擇已儲存，請重啟閘道完成後續步驟。','Choice saved. Restart the gateway to apply pending changes.'],
    switchingMsg:['正在等待在途请求完成并切换内核…','正在等待進行中的請求完成並切換核心…','Draining active requests and switching engine…'],
    dismiss:['完成并进入面板','完成並進入面板','Done'],
    retry:['重新检测','重新偵測','Check again'],
    keepOnFail:['保留 Python，不再提醒','保留 Python，不再提醒','Keep Python and stop reminders'],
    unitAcct:[' 个',' 個',''],
    unitReq:[' 条',' 條',''],
    error:['操作未确认，请刷新查看状态。','操作未確認，請重新整理查看狀態。','Action unconfirmed. Refresh to check the status.'],
    reconnect:['正在重新连接…','正在重新連線…','Reconnecting…'],
    rollback:[
      '如遇兼容性问题，可以直接回退至 v2.6.1，即使当前使用的是 Go 内核，也不需要先切换到 Python 内核。',
      '如遇相容性問題，可以直接回退至 v2.6.1，即使目前使用的是 Go 核心，也不需要先切換到 Python 核心。',
      'You can roll back to v2.6.1 directly from Go without switching to Python first.'
    ],
    evidence:[
      '此前测试过程中没有发现历史数据丢失、重复记账或配置被自动覆盖的问题。',
      '此前測試過程中沒有發現歷史資料遺失、重複記帳或設定被自動覆寫的問題。',
      'Isolated tests found no lost history, duplicate charges or overwritten settings.'
    ],
    backupHint:[
      '仍建议回退前先停止网关并完整备份账号、配置和用量数据。',
      '仍建議回退前先停止閘道並完整備份帳號、設定和用量資料。',
      'Before rolling back, stop the gateway and back up all accounts, settings and usage data.'
    ],
    check:['检查兼容性','檢查相容性','Checking compatibility'],
    p_backup:['正在备份','正在備份','Backing up'],
    convert:['转换账本','轉換帳本','Converting ledger'],
    verify:['核对记录','核對紀錄','Verifying records'],
    p_start:['启动服务','啟動服務','Starting service'],
    health:['等待服务恢复','等待服務恢復','Waiting for service'],
    ready:['兼容性检查通过','相容性檢查通過','Compatibility check passed'],
    auth:['请检查认证设置（启用 Go 不可关闭 API Key 认证）','請檢查驗證設定（啟用 Go 不可關閉 API Key 驗證）','Check authentication settings'],
    policy:['策略不兼容 Go，请检查调度或模型设置','策略不相容 Go，請檢查排程或模型設定','Incompatible Go policy'],
    r_accounts:['请检查账号配置','請檢查帳號設定','Check account configuration'],
    media:['媒体设置暂不支持 Go','媒體設定暫不支援 Go','Incompatible media settings'],
    providers:['供应商配置暂不支持 Go','供應商設定暫不支援 Go','Incompatible provider settings'],
    settings:['请检查网关设置','請檢查閘道設定','Check gateway settings'],
    missing_go:['未检测到匹配的 Go 内核程序','未偵測到匹配的 Go 核心程式','Go engine binary missing'],
    restore:['请先完成待处理的数据恢复','請先完成待處理的資料還原','Finish pending restore first'],
    r_backup:['备份失败，请检查磁盘空间与权限','備份失敗，請檢查磁碟空間與權限','Backup failed'],
    conversion:['转换失败，原数据已保留','轉換失敗，原資料已保留','Conversion failed; original data kept'],
    ledger:['账本校验未通过，请检查用量数据','帳本校驗未通過，請檢查用量資料','Ledger check failed'],
    busy:['服务繁忙或端口被占用，请稍后重试','服務忙碌或連接埠被佔用，請稍後重試','Service busy. Try again later'],
    interrupted:['升级过程被中断，已保留原状态','升級過程中斷，已保留原狀態','Upgrade interrupted'],
    locked:['当前启动环境变量已锁定内核；Docker 用户可移除 WB_GATEWAY_ENGINE 后重建容器以切换。','目前啟動環境變數已鎖定核心；Docker 使用者可移除 WB_GATEWAY_ENGINE 後重建容器切換。','Engine is locked by launcher environment. Remove WB_GATEWAY_ENGINE to unlock switching.']
  };

  const t = key => {
    const lang = window.WB_I18N?.current();
    const row = words[key];
    if(!row) return '—';
    return row[lang==='en' ? 2 : lang==='zh-Hant' ? 1 : 0];
  };
  review.textContent = t('review');

  const endpoint = '/settings/gateway/onboarding';
  const stepSelect = el('StepSelect');
  const stepStorage = el('StepStorage');
  const progressBox = el('Progress');
  const stepDone = el('StepDone');
  const footer = el('Footer');
  const footerBtns = [...footer.querySelectorAll('button[data-wiz]')];

  let snap = null;
  let mode = 'select'; // 'select' | 'storage' | 'running' | 'done' | 'failed'
  let doneMeta = null; // { targetEngine, storageAfter, converted, restartRequired, backup }
  let busy = false;
  let reconnect = false;
  let requested = false;
  let generation = 0;
  let job = '';

  function setBullets(node, items){
    node.replaceChildren(...items.map(line => {
      const li = document.createElement('li');
      li.textContent = line;
      return li;
    }));
  }

  function setChecklist(items){
    el('Checklist').replaceChildren(...items.map(line => {
      const li = document.createElement('li');
      li.textContent = line;
      return li;
    }));
  }

  function ticket(value){
    job = /^[a-f0-9]{24}$/i.test(value || '') ? value : '';
    try {
      if(job) sessionStorage.setItem('wbUpgradeJob', job);
      else sessionStorage.removeItem('wbUpgradeJob');
    } catch {}
  }

  function render(){
    const lang = window.WB_I18N?.current();
    const fmt = new Intl.NumberFormat(lang || undefined, {maximumFractionDigits:10});
    const number = n => Number.isFinite(n) ? fmt.format(n) : '—';
    review.textContent = t('review');
    review.disabled = busy;
    if(!snap) return;

    const wiz = snap.wizard;
    const isHub = snap.repo_profile !== 'go';
    const rec = snap.recommended_engine === 'go' ? 'go' : 'python';

    el('Rollback').textContent = t('rollback');
    el('Evidence').textContent = t('evidence');
    el('BackupHint').textContent = t('backupHint');

    stepSelect.hidden = mode !== 'select';
    stepStorage.hidden = mode !== 'storage';
    progressBox.hidden = mode !== 'running';
    stepDone.hidden = mode !== 'done';
    footer.hidden = !['done', 'failed'].includes(mode);

    el('Error').textContent = '';

    if(mode === 'select'){
      el('Storage').textContent = t('badgeSelect');
      el('Title').textContent = t(isHub ? 'titleHub' : 'titleGo');
      el('Info').textContent = t('infoSelect');
      el('LblEngine').textContent = t('lblEngine');
      el('LblStorage').textContent = t('lblStorage');
      el('LblAccounts').textContent = t('lblAccounts');
      el('LblRequests').textContent = t('lblRequests');
      el('LblConverted').textContent = t('lblConverted');

      el('CurrentEngine').textContent = t(snap.running_engine === 'go' ? 'goEngine' : 'pyEngine');
      el('CurrentStorage').textContent = snap.storage === 'sqlite' ? 'SQLite'
        : snap.storage === 'jsonl' ? 'JSONL' : t('emptyStorage');
      el('Accounts').textContent = number(snap.accounts) + t('unitAcct');
      el('Requests').textContent = number(snap.requests) + t('unitReq');
      el('Tokens').textContent = number(snap.tokens);
      el('Credit').textContent = number(snap.credit);
      el('ConvertState').textContent = t(snap.converted ? 'convDone'
        : snap.storage === 'empty' ? 'convNone' : 'convPending');

      el('PyTitle').textContent = '🐍 ' + t('pyEngine');
      el('GoTitle').textContent = '⚡ ' + t('goEngine');
      el('CardPython').classList.toggle('recommended', rec === 'python');
      el('CardGo').classList.toggle('recommended', rec === 'go');
      if(isHub){
        el('RecPython').hidden = false;
        el('RecGo').hidden = false;
        el('RecPython').classList.remove('perf');
        el('RecGo').classList.toggle('perf', rec !== 'go');
        el('RecPython').textContent = t('pyBadgeHub');
        el('RecGo').textContent = t('goBadgeHub');
      }else{
        el('RecPython').hidden = rec !== 'python';
        el('RecGo').hidden = rec !== 'go';
        el('RecPython').classList.remove('perf');
        el('RecGo').classList.remove('perf');
        el('RecPython').textContent = t('recommended');
        el('RecGo').textContent = t('recommended');
      }

      const pyKey = isHub
        ? (lang==='en' ? 'pyBulletsHubEn' : lang==='zh-Hant' ? 'pyBulletsHubHant' : 'pyBulletsHub')
        : (lang==='en' ? 'pyBulletsGoEn' : lang==='zh-Hant' ? 'pyBulletsGoHant' : 'pyBulletsGo');
      const goKey = isHub
        ? (lang==='en' ? 'goBulletsBaseEn' : lang==='zh-Hant' ? 'goBulletsBaseHant' : 'goBulletsBase')
        : (lang==='en' ? 'goBulletsRepoEn' : lang==='zh-Hant' ? 'goBulletsRepoHant' : 'goBulletsRepo');
      setBullets(el('PythonBullets'), words[pyKey]);
      setBullets(el('GoBullets'), words[goKey]);

      el('HubLink').hidden = isHub;
      el('HubLink').textContent = t('hubLink');
      el('GoLink').hidden = true;

      const btnPy = el('ChoosePython');
      const btnGo = el('ChooseGo');
      btnPy.className = rec === 'python' ? 'primary' : 'sec';
      btnGo.className = rec === 'go' ? 'primary' : 'sec';
      btnPy.textContent = t(snap.running_engine === 'python' ? 'keepPythonBtn' : 'usePython');
      if(snap.running_engine === 'go') btnGo.textContent = t('keepGoBtn');
      else btnGo.textContent = t(snap.storage === 'jsonl' && snap.launch_mode === 'unified' ? 'convertGo' : 'useGo');

      const lockedGo = snap.locked && snap.running_engine !== 'go';
      const lockedPy = snap.locked && snap.running_engine !== 'python';
      const goBlocked = snap.running_engine !== 'go' && (!snap.go_available
        || (snap.launch_mode === 'unified' && snap.go_reason && snap.go_reason !== 'ready'));
      btnPy.disabled = busy || lockedPy;
      btnGo.disabled = busy || lockedGo || goBlocked;

      const reasonKey = snap.locked ? 'locked'
        : (snap.running_engine !== 'go' && snap.go_reason && snap.go_reason !== 'ready')
          ? (['accounts','backup'].includes(snap.go_reason) ? 'r_'+snap.go_reason : snap.go_reason)
          : '';
      el('Result').textContent = reasonKey ? t(reasonKey) : '';
      el('Result').classList.toggle('blocked', !!reasonKey);
      return;
    }

    if(mode === 'storage'){
      el('Storage').textContent = t('badgeSelect');
      el('Title').textContent = t('storageTitle');
      el('Info').textContent = '';
      el('StorageTitle').textContent = t('pyEngine') + ' · JSONL / SQLite';
      el('StorageHint').textContent = t(snap.launch_mode === 'unified' ? 'storageHintUnified' : 'storageHintDirect');
      el('StorageStats').textContent = number(snap.requests) + t('unitReq') + ' · '
        + number(snap.tokens) + ' Tokens · ' + number(snap.credit);
      el('StorageBack').textContent = t('storageBack');
      el('KeepJsonl').textContent = t('keepJsonl');
      el('ConvertPython').textContent = t('convertPy');
      el('StorageBack').disabled = busy;
      el('KeepJsonl').disabled = busy;
      el('ConvertPython').disabled = busy;
      el('Result').textContent = '';
      el('Result').classList.remove('blocked');
      return;
    }

    if(mode === 'running'){
      el('Storage').textContent = t('badgeRunning');
      el('Title').textContent = t('titleRunning');
      el('Info').textContent = t('infoRunning');
      el('Result').textContent = '';
      el('Result').classList.remove('blocked');
      if(wiz && wiz.state === 'running'){
        const percent = Math.max(0, Math.min(100, Number(wiz.percent) || 0));
        progressBox.querySelector('progress').removeAttribute('value');
        progressBox.querySelector('progress').value = percent;
        const phase = ['start','backup'].includes(wiz.phase) ? 'p_'+wiz.phase : wiz.phase;
        el('Phase').textContent = (reconnect ? t('reconnect') : t(phase)) + ' · ' + percent + '%'
          + (wiz.total > 0 ? ' · ' + number(wiz.processed) + ' / ' + number(wiz.total) : '');
      }else{
        progressBox.querySelector('progress').removeAttribute('value');
        el('Phase').textContent = t('switchingMsg');
      }
      return;
    }

    if(mode === 'done'){
      const meta = doneMeta || {};
      const targetEngine = meta.targetEngine || snap.target_engine || snap.running_engine;
      const converted = !!meta.converted;
      const backupFile = meta.backup ?? wiz?.backup ?? '';
      const paren = val => (lang === 'en' ? ' (' + val + ')' : '（' + val + '）');
      el('Storage').textContent = t('badgeDone') + ' · ' + (targetEngine === 'go' ? 'Go' : 'Python');
      el('Title').textContent = t('titleDone');
      el('Info').textContent = t('infoDone');
      const items = [t('checkEngine')];
      if(meta.verified){
        if(backupFile) items.push(t('checkBackup'));
        items.push(converted ? t('checkConvert') : t('checkSqliteReady'));
        items.push(
          t('checkRequests') + paren(number(meta.requests) + t('unitReq')),
          t('checkTokens') + paren(number(meta.tokens)),
          t('checkCredit') + paren(number(meta.credit))
        );
      }else if(meta.storagePending === 'sqlite'){
        items.push(t('checkPendingSqlite'));
      }else if(meta.storageAfter === 'sqlite' || snap.storage === 'sqlite'){
        items.push(t('checkSqliteReady'));
      }else if(meta.storageAfter === 'jsonl' || snap.storage === 'jsonl'){
        items.push(t('checkKeepJsonl'));
      }
      setChecklist(items);
      el('RestartNote').hidden = !meta.restartRequired;
      el('RestartNote').textContent = meta.restartRequired
        ? t(snap.launch_mode === 'unified' ? 'restartUnified' : 'restartDirect') : '';
      el('BackupBox').hidden = !backupFile;
      if(backupFile){
        el('Backup').textContent = backupFile;
        el('BackupSummary').textContent = t('backup') + ' · '
          + (backupFile.length > 34 ? backupFile.slice(0,18) + '…' + backupFile.slice(-12) : backupFile);
      }
      el('Result').textContent = '';
      el('Result').classList.remove('blocked');
      for(const b of footerBtns){
        const act = b.dataset.wiz;
        b.hidden = act !== 'dismiss';
        b.textContent = t('dismiss');
        b.disabled = busy;
      }
      return;
    }

    if(mode === 'failed'){
      const reason = wiz?.reason || 'policy';
      const rKey = ['accounts','backup'].includes(reason) ? 'r_'+reason : reason;
      el('Storage').textContent = t('badgeFailed');
      el('Title').textContent = t('titleFailed');
      el('Info').textContent = t('infoFailed');
      el('Result').textContent = t(rKey);
      el('Result').classList.add('blocked');
      const backupFile = wiz?.backup || '';
      el('BackupBox').hidden = !backupFile;
      stepDone.hidden = !backupFile;
      el('Checklist').replaceChildren();
      el('RestartNote').hidden = true;
      if(backupFile){
        el('Backup').textContent = backupFile;
        el('BackupSummary').textContent = t('backup') + ' · '
          + (backupFile.length > 34 ? backupFile.slice(0,18) + '…' + backupFile.slice(-12) : backupFile);
      }
      for(const b of footerBtns){
        const act = b.dataset.wiz;
        b.hidden = act === 'dismiss';
        b.textContent = t(act === 'review' ? 'retry' : 'keepOnFail');
        b.disabled = busy;
      }
    }
  }

  async function probe(path){
    const headers = path === '/upgrade/progress' && job ? {'X-WB-Upgrade-ID': job} : {};
    return fetch(path, {headers, cache:'no-store', credentials:'omit', redirect:'error',
                        signal:AbortSignal.timeout(4500)});
  }

  async function follow(){
    let seen = false, misses = 0;
    const currentGen = generation;
    while(mode === 'running' && currentGen === generation){
      await new Promise(resolve => setTimeout(resolve, 1200));
      if(currentGen !== generation) return;
      try {
        const res = await probe('/upgrade/progress');
        if(!res.ok) throw Error();
        const {phase, percent, processed, total} = await res.json();
        if(!phase || !Number.isFinite(percent)) throw Error();
        if(snap?.wizard) Object.assign(snap.wizard, {phase, percent, processed, total});
        seen = true; misses = 0; reconnect = false;
        render();
        if(!['done','failed'].includes(phase)) continue;
      } catch {
        reconnect = true; misses++; render();
        if(misses < 2) continue;
      }
      try {
        const response = await probe('/health');
        if(response.status !== 200) continue;
        const health = await response.json().catch(() => null);
        if(health?.upgrading || health?.ok === false) continue;
        if(!seen && PANEL_READY){
          try {
            const check = await getJSON(endpoint);
            const ws = check.onboarding?.wizard?.state;
            if(!['done','failed'].includes(ws)) continue;
          } catch { if(PANEL_READY) continue; }
        }
        ticket('');
        panelClearToken();
        window.location.reload();
        return;
      } catch {}
    }
  }

  function applySnapshot(nextSnap, openIfNeeded){
    snap = nextSnap;
    const lockHidden = !snap || (snap.locked && !snap.wizard && snap.storage !== 'jsonl');
    review.hidden = !PANEL_READY || lockHidden;
    review.textContent = t('review');
    review.disabled = busy;
    if(!snap) return;

    const wiz = snap.wizard;
    if(wiz?.state === 'running'){
      let id = wiz.job;
      try { id ||= sessionStorage.getItem('wbUpgradeJob'); } catch {}
      ticket(id);
      mode = 'running';
      render();
      if(!dialog.open){ dialog.showModal(); el('Title').focus(); }
      follow();
      return;
    }
    ticket('');
    if(wiz?.state === 'done'){
      mode = 'done';
      doneMeta = {
        targetEngine: snap.target_engine || snap.running_engine,
        storageAfter: wiz.storage || snap.storage,
        converted: snap.wizard_converted === true,
        verified: true,
        requests: wiz.requests,
        tokens: wiz.tokens,
        credit: wiz.credit,
        restartRequired: false,
        backup: wiz.backup || '',
      };
      render();
      if(!dialog.open){ dialog.showModal(); el('Title').focus(); }
      return;
    }
    if(wiz?.state === 'failed'){
      mode = 'failed';
      render();
      if(!dialog.open){ dialog.showModal(); el('Title').focus(); }
      return;
    }
    if(openIfNeeded){
      mode = 'select';
      doneMeta = null;
      render();
      if(!dialog.open){ dialog.showModal(); el('Title').focus(); }
    }
  }

  async function load(openInitial){
    const current = generation;
    try {
      const res = await getJSON(endpoint + (openInitial ? '?detail=1' : ''));
      if(current !== generation || !PANEL_READY || !res?.ok) return;
      const s = res.onboarding;
      applySnapshot(s, !!openInitial || !!s?.required);
    } catch {}
  }

  async function submitAction(body){
    if(busy || !snap) return;
    const current = generation;
    busy = true;
    render();
    try {
      const res = await postJSON(endpoint, body);
      if(current !== generation || !PANEL_READY) return;
      if(!res?.ok) throw Error();
      if(res.onboarding) snap = res.onboarding;
      if(res.wizard && snap) snap.wizard = res.wizard;
      review.hidden = !PANEL_READY || !snap || (snap.locked && !snap.wizard && snap.storage !== 'jsonl');

      if(res.result === 'converting' && res.wizard?.state === 'running'){
        ticket(res.wizard.job);
        mode = 'running';
        render();
        follow();
        return;
      }
      if(res.result === 'failed' || res.wizard?.state === 'failed'){
        mode = 'failed';
        render();
        return;
      }
      if(res.result === 'switching' || res.switching){
        mode = 'running';
        render();
        setTimeout(() => {
          if(current === generation || !PANEL_READY){
            panelClearToken();
            window.location.reload();
          }
        }, 5000);
        return;
      }
      if(res.result === 'restart_required' || res.restart_required){
        mode = 'done';
        doneMeta = {
          targetEngine: body.action === 'choose_go' ? 'go' : 'python',
          storageAfter: res.storage_pending || snap?.storage,
          storagePending: res.storage_pending || '',
          converted: false,
          restartRequired: true,
          backup: '',
        };
        render();
        return;
      }
      if(res.result === 'review'){
        mode = 'select';
        doneMeta = null;
        render();
        if(!dialog.open){ dialog.showModal(); el('Title').focus(); }
        return;
      }
      if(body.action === 'dismiss'){
        mode = 'select';
        doneMeta = null;
        if(dialog.open) dialog.close();
        return;
      }
      mode = 'done';
      doneMeta = {
        targetEngine: body.action === 'choose_go' ? 'go' : 'python',
        storageAfter: body.convert_sqlite ? 'sqlite' : (snap?.storage || 'jsonl'),
        converted: !!body.convert_sqlite,
        restartRequired: false,
        backup: '',
      };
      render();
    } catch {
      if(current !== generation) return;
      el('Error').textContent = t('error');
    } finally {
      if(current === generation){
        busy = false;
        render();
      }
    }
  }

  el('ChoosePython').onclick = () => {
    if(busy || !snap) return;
    if(snap.running_engine === 'python' && snap.storage === 'jsonl'){
      mode = 'storage';
      render();
      return;
    }
    submitAction({action:'choose_python', convert_sqlite:false});
  };
  el('ChooseGo').onclick = () => {
    if(busy || !snap) return;
    submitAction({action:'choose_go'});
  };
  el('StorageBack').onclick = () => {
    if(busy) return;
    mode = 'select';
    render();
  };
  el('KeepJsonl').onclick = () => submitAction({action:'choose_python', convert_sqlite:false});
  el('ConvertPython').onclick = () => submitAction({action:'choose_python', convert_sqlite:true});

  review.onclick = () => submitAction({action:'review'});
  footerBtns.forEach(btn => {
    btn.onclick = () => {
      const act = btn.dataset.wiz;
      if(act === 'review') submitAction({action:'review'});
      else if(act === 'keep') submitAction({action:'choose_python', convert_sqlite:false});
      else if(act === 'dismiss') submitAction({action:'dismiss'});
    };
  });

  dialog.addEventListener('cancel', event => {
    if(mode === 'running' || !snap?.confirmed){
      event.preventDefault();
      return;
    }
    if(mode === 'done'){
      event.preventDefault();
      submitAction({action:'dismiss'});
    }
  });

  new MutationObserver(render).observe(document.documentElement, {attributes:true, attributeFilter:['data-lang']});

  window.gatewayWizard = {
    review(){ return submitAction({action:'review'}); },
    configure(settings, initial){
      if(!PANEL_READY) return;
      if(initial && !requested){
        requested = true;
        return load(false);
      }
      if(!snap && !requested){
        requested = true;
        return load(false);
      }
    },
    reset(){
      if(mode === 'running') return;
      generation++; requested = false; busy = false; snap = null; doneMeta = null; mode = 'select';
      review.hidden = true;
      if(dialog.open) dialog.close();
    }
  };
})();

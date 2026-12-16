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
      ['ready','rollback'].includes(upgrade.reason);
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
    if(!confirm(tr(question)+'\n\n'+tr('切换沿用当前账本，不会用备份覆盖历史记录。'))) return;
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
    el('ClearUnresolved').disabled=busy || testing || reading || !hasUnresolved;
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
    if(!hasUnresolved && !unresolvedError && unresolvedMsg && unresolvedMsg!=='已核销未决账单并解除锁定。'){
      unresolvedMsg='';
    }
    el('UnresolvedBar').hidden=!hasUnresolved && !unresolvedMsg;
    text('UnresolvedStatus',tr(unresolvedMsg || (hasUnresolved?'存在未决账单时请先核对账本与最近请求，确认后可解除暂停锁。':'')));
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
    if(!confirm(tr(restart?'确定重启 Python 管理面板？面板会短暂断开，可能需要重新登录。':'确定让 Go 重新读取已保存的账号和调度配置？'))) return;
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
    if(!confirm(tr('确定核销未决账单并恢复 Go 原生请求？请先确认账本与最近请求。'))) return;
    submitting=true;
    clearTimeout(timer);
    unresolvedError=false;
    unresolvedMsg='正在核销未决账单…';
    text('UnresolvedStatus',tr(unresolvedMsg));
    el('UnresolvedStatus').dataset.warn='0';
    controls();
    try{
      const result=await postJSON('/settings/gateway/clear-unresolved',{});
      if(!result?.ok) throw new Error('clear failed');
      unresolvedError=false;
      unresolvedMsg='已核销未决账单并解除锁定。';
    }catch{
      unresolvedError=true;
      unresolvedMsg='核销未决账单失败，请检查运行日志。';
    }finally{
      submitting=false;
      controls();
      refresh();
    }
  };
  async function save(apply){
    if(upgrade || managed || testing || !data || submitting || switching || stale) return;
    if(apply && !confirm(tr('确定重启网关内核？切换期间暂不接收新请求，超时后保留当前内核。'))) return;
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
  const wake=()=>{if(visible())refresh();else if(!switching)clearTimeout(timer);};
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

// The management session belongs to the old process. Progress and health
// remain public on the same origin during the handoff.
(function installGatewayWizard(){
  const dialog = document.getElementById('gatewayWizard');
  const el = name => document.getElementById('gw'+name);
  const review = el('Review');
  if(!dialog?.showModal || !review || typeof MutationObserver !== 'function') return;
  const words = {
    review:['重新打开 Go 升级向导','重新開啟 Go 升級精靈','Review Go upgrade'],
    offer:['切换到 Go 内核','切換到 Go 核心','Switch to the Go engine'],
    running:['正在升级，请保持页面打开','正在升級，請保持頁面開啟','Upgrading • keep this page open'],
    done:['升级成功','升級成功','Upgrade complete'],
    failed:['升级未完成','升級未完成','Upgrade failed'],
    sqlite:['沿用当前 SQLite 账本，无需转换。','沿用目前的 SQLite 帳本，無需轉換。','Keep the current SQLite ledger without conversion.'],
    jsonl:['先备份历史记录，再将 JSONL 转为 SQLite。','先備份歷史紀錄，再將 JSONL 轉為 SQLite。','Back up the history, then convert JSONL to SQLite.'],
    notice:['切换时会等待在途请求结束，服务将短暂中断。恢复后请重新登录。', '切換時會等待進行中的請求結束，服務將短暫中斷。恢復後請重新登入。', 'Active requests will finish before a brief interruption. Sign in again when service resumes.'],
    report:['升级报告','升級報告','Upgrade report'],
    accounts:['账号数','帳號數','Accounts'],requests:['历史请求','歷史請求','Historical requests'],credit:['积分','點數','Credits'],
    backup:['备份文件','備份檔案','Backup file'],
    later:['稍后再说','稍後再說','Later'],keep:['保留 Python，不再提醒','保留 Python，不再提醒','Keep Python and stop reminders'],
    toGo:['启用 Go','啟用 Go','Enable Go'],
    start:['转换并启用 Go','轉換並啟用 Go','Convert and enable Go'],dismiss:['已查看报告','已檢視報告','Dismiss report'],
    error:['操作未确认，请刷新查看状态。','操作未確認，請重新整理查看狀態。','Action unconfirmed. Refresh to check the status.'],
    reconnect:['正在重新连接…','正在重新連線…','Reconnecting…'],
    check:['检查兼容性','檢查相容性','Checking compatibility'],
    p_backup:['正在备份','正在備份','Backing up'],convert:['转换账本','轉換帳本','Converting ledger'],
    verify:['核对记录','核對紀錄','Verifying records'],p_start:['启动服务','啟動服務','Starting service'],
    health:['等待服务恢复','等待服務恢復','Waiting for service'],
    ready:['兼容性检查通过','相容性檢查通過','Compatibility check passed'],
    auth:['请检查认证设置','請檢查驗證設定','Check authentication settings'],
    policy:['策略不兼容','策略不相容','Incompatible policy'],
    r_accounts:['请检查账号配置','請檢查帳號設定','Check account configuration'],
    media:['媒体设置不兼容','媒體設定不相容','Incompatible media settings'],
    providers:['供应商配置不兼容','供應商設定不相容','Incompatible provider settings'],
    settings:['请检查网关设置','請檢查閘道設定','Check gateway settings'],
    missing_go:['未找到 Go 内核','找不到 Go 核心','Go engine missing'],
    restore:['请检查恢复状态','請檢查還原狀態','Check restore status'],
    r_backup:['备份失败','備份失敗','Backup failed'],conversion:['转换失败','轉換失敗','Conversion failed'],
    ledger:['账本检查失败','帳本檢查失敗','Ledger check failed'],
    busy:['服务繁忙，请稍后重试','服務忙碌，請稍後再試','Service busy. Try again later.'],
    interrupted:['升级中断','升級中斷','Upgrade interrupted']
  };
  const endpoint = '/settings/gateway/wizard';
  const actions = [...dialog.querySelectorAll('button[data-wiz]')];
  let state, unavailable=false, busy=false, requested=false, generation=0, reconnect=false;
  function render(){
    const lang=window.WB_I18N?.current();
    const t=k=>words[k]?.[lang==='en'?2:lang==='zh-Hant'?1:0] || '—';
    review.textContent=t('review');
    review.disabled=busy;
    if(!state) return;
    const s=state, running=s.state==='running', report=['done','failed'].includes(s.state);
    const fmt=new Intl.NumberFormat(lang,{maximumFractionDigits:10});
    const number=n=>Number.isFinite(n)?fmt.format(n):'—';
    dialog.querySelectorAll('[data-wiz]').forEach(node=>node.textContent=t(node.dataset.wiz==='start' && s.storage==='sqlite'?'toGo':node.dataset.wiz));
    el('Storage').textContent=(report?t('report'):'Go')+' · '+(s.storage==='sqlite'?'SQLite':s.state==='done'?'JSONL → SQLite':'JSONL');
    el('Title').textContent=t(s.state);
    el('Info').textContent=report?'':t(s.storage)+' '+t('notice');
    for(const key of ['Accounts','Requests','Tokens','Credit']) el(key).textContent=number(s[key.toLowerCase()]);
    el('Backup').textContent=s.backup || '—';
    dialog.querySelector('summary').textContent=t('backup')+' · '+(s.backup?.length>34?s.backup.slice(0,18)+'…'+s.backup.slice(-12):s.backup || '—');
    el('Result').textContent=t(['accounts','backup'].includes(s.reason)?'r_'+s.reason:s.reason);
    el('Result').classList.toggle('blocked',s.reason!=='ready');
    el('Progress').hidden=!running;
    if(running){
      const percent=Math.max(0,Math.min(100,Number(s.percent)||0));
      el('Progress').querySelector('progress').value=percent;
      const phase=['start','backup'].includes(s.phase)?'p_'+s.phase:s.phase;
      el('Phase').textContent=(reconnect?t('reconnect'):t(phase))+' · '+percent+'%'+
        (s.total>0?' · '+number(s.processed)+' / '+number(s.total):'');
    }
    for(const b of actions){
      const action=b.dataset.wiz;
      b.hidden=running || (report !== (action==='dismiss'));
      b.disabled=busy || (action==='start' && s.reason!=='ready');
    }
  }
  let job='';
  function ticket(value){
    job=/^[a-f0-9]{24}$/i.test(value)?value:'';
    try {
      if(job) sessionStorage.setItem('wbUpgradeJob',job);
      else sessionStorage.removeItem('wbUpgradeJob');
    } catch {}
  }
  async function probe(path){
    const headers=path==='/upgrade/progress' && job?{'X-WB-Upgrade-ID':job}:{};
    return fetch(path,{headers,cache:'no-store',credentials:'omit',redirect:'error',signal:AbortSignal.timeout(4500)});
  }
  async function follow(){
    let seen=false, misses=0;
    while(state?.state==='running'){
      await new Promise(resolve=>setTimeout(resolve,1200));
      try {
        const res=await probe('/upgrade/progress');
        if(!res.ok) throw Error();
        const {phase,percent,processed,total}=await res.json();
        if(!phase || !Number.isFinite(percent)) throw Error();
        Object.assign(state,{phase,percent,processed,total});
        seen=true; misses=0; reconnect=false;
        render();
        if(!['done','failed'].includes(phase)) continue;
      } catch {
        reconnect=true; misses++; render();
        if(misses<2) continue;
      }
      try {
        const response=await probe('/health');
        if(response.status!==200) continue;
        const health=await response.json().catch(()=>null);
        if(health?.upgrading || health?.ok===false) continue;
        // A fast switch can finish between polls. If the progress server
        // was never seen, first rule out the original, still draining host.
        if(!seen && PANEL_READY){
          try {
            const result=await getJSON(endpoint);
            if(!['done','failed'].includes(result.wizard?.state)) continue;
          } catch { if(PANEL_READY) continue; }
        }
        ticket('');
        panelClearToken();
        window.location.reload();
        return;
      } catch { /* The temporary listener may just have closed. */ }
    }
  }
  async function request(action){
    if(busy || review.hidden || state?.state==='running') return;
    const current=generation;
    busy=true; el('Error').textContent=''; render();
    try {
      const result=await (action?postJSON(endpoint,{action}):getJSON(endpoint));
      if(current!==generation || !PANEL_READY) return;
      if(!result.ok) throw Error();
      state=result.wizard;
      unavailable=!state;
      review.hidden=unavailable;
      if(state?.state==='running'){
        let id=state.job;
        try { id ||= sessionStorage.getItem('wbUpgradeJob'); } catch {}
        ticket(id);
      } else ticket('');
      if(!['offer','running','done','failed'].includes(state?.state)){
        state=null;
        if(dialog.open) dialog.close();
        return;
      }
      render();
      if(!dialog.open){ dialog.showModal(); el('Title').focus(); }
      if(state.state==='running') follow();
    } catch {
      if(current!==generation) return;
      const lang=window.WB_I18N?.current();
      const msg=words.error[lang==='en'?2:lang==='zh-Hant'?1:0];
      if(dialog.open) el('Error').textContent=msg;
      else toast(msg,'error');
    } finally {
      if(current===generation){busy=false;render();}
    }
  }
  review.onclick=()=>request('review');
  actions.forEach(b=>b.onclick=()=>request(b.dataset.wiz));
  dialog.addEventListener('cancel',event=>{
    event.preventDefault();
    if(state?.state==='offer') request('later');
    else if(state?.state!=='running') request('dismiss');
  });
  new MutationObserver(render).observe(document.documentElement,{attributes:true,attributeFilter:['data-lang']});
  window.gatewayWizard={
    review(){return request('review');},
    configure(enabled,initial){
      review.hidden=!enabled || unavailable;
      if(enabled && initial && !requested){requested=true;return request();}
    },
    reset(){
      if(state?.state==='running') return;
      generation++; unavailable=false; requested=false; busy=false; state=null; review.hidden=true;
      if(dialog.open) dialog.close();
    }
  };
  render();
})();

(function installGoCoreNotice(){
  const el = name => document.getElementById('gcn'+name);
  const dialog = document.getElementById('goCoreNoticeDialog');
  if(!dialog?.showModal) return;
  const python = el('SwitchPython'), go = el('Go'), ack = el('Ack');
  const copy = {
    badge:['网关内核', '閘道核心', 'Gateway engine'],
    title:['请选择要使用的网关内核','請選擇要使用的閘道核心','Choose your gateway engine'],
    desc:[
      '两个项目目前同步维护 Python 和 Go 内核。如果使用 Go 时出现兼容问题，可以切换到 Python。',
      '兩個專案目前同步維護 Python 和 Go 核心。如果使用 Go 時遇到相容性問題，可以切換到 Python。',
      'Both projects currently maintain the Python and Go engines. If you encounter compatibility issues with Go, you can switch to Python.'
    ],
    project:['查看 Go 独立项目 ↗','查看 Go 獨立專案 ↗','View Go project ↗'],
    rollback:[
      '即使当前使用 Go 内核，也可以直接回退到 v2.6.1，无需先切换到 Python 内核。',
      '即使目前使用 Go 核心，也可以直接回退至 v2.6.1，無需先切換至 Python 核心。',
      'You can roll back to v2.6.1 directly from Go without switching to Python first.'
    ],
    evidence:[
      '在使用模拟数据的隔离测试中，未发现历史数据丢失、重复记账或配置被自动覆盖。',
      '在使用模擬資料的隔離測試中，未發現歷史資料遺失、重複記帳或設定遭自動覆寫。',
      'In isolated tests with simulated data, we saw no lost history, duplicate charges or overwritten settings.'
    ],
    backup:[
      '建议回退前先停止网关，完整备份账号、配置和用量账本。',
      '建議回退前先停止閘道，完整備份帳號、設定和用量帳本。',
      'Before rolling back, stop the gateway and back up all accounts, settings and usage data.'
    ],
    currentGo:['当前使用 Go 原生内核','目前使用 Go 原生核心','Running Go native'],
    currentPython:['当前使用 Python 经典内核','目前使用 Python 經典核心','Running Python classic'],
    checking:['正在检测当前内核…','正在偵測目前核心…','Checking the running engine…'],
    unavailable:['暂时无法确认当前内核','暫時無法確認目前核心','Unable to confirm the running engine'],
    retry:['重新检测','重新偵測','Check again'],
    pendingGo:['下次启动已选择 Go。','下次啟動已選擇 Go。','Go is selected for the next start.'],
    pendingPython:['下次启动已选择 Python。','下次啟動已選擇 Python。','Python is selected for the next start.'],
    settings:['请在设置中的网关内核页面查看切换选项。','請在設定中的閘道核心頁面查看切換選項。','See Gateway engine in Settings for switching options.'],
    fromGo:['切换到 Python 时，网关会等待在途请求结束并重启。账号、配置和 SQLite 账本继续沿用。','切換到 Python 時，閘道會等待進行中的請求結束並重新啟動。帳號、設定與 SQLite 帳本繼續沿用。','Switching to Python drains active requests and restarts the gateway. Your accounts, settings and SQLite ledger are retained.'],
    fromPython:['切换到 Go 需要兼容的 SQLite 账本。保存选择后，请手动重启启动器或容器。','切換到 Go 需要相容的 SQLite 帳本。儲存選擇後，請手動重新啟動啟動器或容器。','Go requires a compatible SQLite ledger. Restart the launcher or container after saving.'],
    locked:['启动方式已锁定内核。可确认继续使用当前内核。Docker 用户如需切换，请移除 WB_GATEWAY_ENGINE 并保留原数据挂载重建容器。','啟動方式已鎖定核心。可確認繼續使用目前核心。Docker 使用者如需切換，請移除 WB_GATEWAY_ENGINE 並保留原資料掛載重建容器。','Your launcher controls the engine. Confirm the current engine to continue. For Docker, remove WB_GATEWAY_ENGINE and recreate the container with its existing data mounts to enable switching.'],
    wizard:['如需使用 Go，请先在升级向导中检查数据并确认转换。','如需使用 Go，請先在升級精靈中檢查資料並確認轉換。','Review your data in the upgrade wizard before switching to Go.'],
    review:['打开 Go 升级向导','開啟 Go 升級精靈','Review Go upgrade'],
    keepGo:['继续使用 Go','繼續使用 Go','Keep using Go'],
    keepPython:['继续使用 Python','繼續使用 Python','Keep using Python'],
    toGo:['切换到 Go','切換到 Go','Switch to Go'],
    toPython:['切换到 Python','切換到 Python','Switch to Python'],
    confirmPython:['确定切换到 Python 吗？请先保存其他修改。网关将短暂重启，恢复后请重新登录。','確定切換到 Python 嗎？請先儲存其他修改。閘道將短暫重新啟動，恢復後請重新登入。','Switch to Python? Save other changes first. The gateway will restart and you will need to sign in again.'],
    confirmGo:['确定下次启动使用 Go 吗？保存后请手动重启。', '確定下次啟動使用 Go 嗎？儲存後請手動重新啟動。', 'Use Go on the next start? Restart manually after saving.'],
    switching:['正在等待请求结束并切换到 Python…','正在等待請求結束並切換到 Python…','Finishing active requests and switching to Python…'],
    restart:['已保存选择。请手动重启启动器或容器使其生效。','已儲存選擇。請手動重新啟動啟動器或容器使其生效。','Choice saved. Restart your launcher or container to apply it.'],
    failed:['无法保存选择。请检查账本及启动条件，或选择继续使用当前内核。','無法儲存選擇。請檢查帳本及啟動條件，或選擇繼續使用目前核心。','Unable to save. Check the ledger and startup requirements or keep the current engine.'],
    ack:['我知道了','我知道了','Got it']
  };
  const t = key => {
    const lang = window.WB_I18N?.current();
    return copy[key][lang==='en' ? 2 : lang==='zh-Hant' ? 1 : 0];
  };
  const key = 'wb-engine-choice:maintenance-v4';
  let state = null, completed = false;
  function render(){
    if(!state) return;
    const {isGo,locked,wizard,busy,status,error} = state;
    el('Badge').textContent = t('badge');
    el('Title').textContent = t('title');
    el('Desc').textContent = t('desc');
    el('Rollback').textContent = t('rollback');
    el('Evidence').textContent = t('evidence');
    el('Backup').textContent = t('backup');
    el('Project').textContent = t('project');
    if(!state.engine){
      el('Current').textContent = t(state.checking ? 'checking' : 'unavailable');
      el('Detail').textContent = '';
      python.hidden = go.hidden = el('Status').hidden = el('Error').hidden = true;
      ack.hidden = state.checking;
      ack.textContent = t('retry');
      return;
    }
    el('Current').textContent = t(isGo ? 'currentGo' : 'currentPython');
    const detail = locked ? (state.panelSwitch ? 'settings' : 'locked') : wizard ? 'wizard' : isGo ? 'fromGo' : 'fromPython';
    el('Detail').textContent = (state.pending ? t(state.pending)+' ' : '') + t(detail);
    python.textContent = t(isGo ? 'toPython' : 'keepPython');
    go.textContent = t(isGo ? 'keepGo' : wizard ? 'review' : 'toGo');
    python.disabled = busy || (locked && isGo);
    go.disabled = busy || (locked && !isGo);
    python.hidden = go.hidden = status==='restart';
    ack.hidden = status!=='restart';
    ack.textContent = t('ack');
    el('Status').hidden = !status;
    el('Status').textContent = status ? t(status) : '';
    el('Error').hidden = !error;
    el('Error').textContent = error ? t('failed') : '';
  }
  async function detect(){
    const current=state;
    if(!current || current.checking || current.busy || completed) return;
    current.checking=true;
    current.engine=null;
    render();
    const controller=current.controller=new AbortController();
    const timer=setTimeout(()=>controller.abort(),8000);
    let d;
    try { d=await getJSON('/settings/gateway',{signal:controller.signal}); }
    catch {}
    finally { clearTimeout(timer); current.controller=null; }
    if(state!==current || !PANEL_READY) return;
    current.checking=false;
    current.engine=gatewayActiveEngine(d);
    if(current.engine){
      current.isGo=current.engine==='go';
      current.wizard=!current.isGo && current.wizardEnabled;
      current.locked=!current.switchable || d.upgrade?.locked===true;
      current.panelSwitch=!d.upgrade && !d.override && !d.runtime.managed_panel;
      const next=d.upgrade ? d.upgrade.next : current.panelSwitch && d.pending
        ? ({native:'go',python:'python'})[d.saved?.mode] : null;
      current.pending=next && next!==current.engine && ['go','python'].includes(next)
        ? (next==='go' ? 'pendingGo' : 'pendingPython') : null;
    }
    render();
  }
  function show(){
    if(!PANEL_READY || !state?.ready || completed || document.querySelector('dialog[open]')) return;
    detect();
    dialog.showModal();
    el('Title').focus();
  }
  function remember(engine){
    completed = true;
    try { localStorage.setItem(key, state.version + ':' + engine); } catch {}
  }
  async function choose(engine){
    const current = state;
    if(!current?.engine || current.busy || completed) return;
    if(engine===current.engine){
      remember(engine);
      dialog.close();
      return;
    }
    if(current.locked) return;
    if(current.wizard){
      current.ready = false;
      dialog.close();
      await window.gatewayWizard.review();
      if(state===current){current.ready=true;show();}
      return;
    }
    if(!confirm(t(current.isGo ? 'confirmPython' : 'confirmGo'))) return;
    current.busy = true;
    current.error = false;
    render();
    try {
      const result = await postJSON('/settings/gateway/next-engine',{engine});
      if(state!==current) return;
      if(!result?.ok || !(result.restart_required || result.switching)) throw Error();
      remember(engine);
      if(result.restart_required){
        current.status = 'restart';
      }else{
        current.status = 'switching';
        setTimeout(()=>{
          if(state===current || !PANEL_READY){
            panelClearToken();
            window.location.reload();
          }
        },5000);
      }
    }catch{
      current.error = true;
      current.busy = false;
    }
    if(state===current) render();
  }
  python.onclick=()=>choose('python');
  go.onclick=()=>choose('go');
  ack.onclick=()=>state?.engine ? dialog.close() : detect();
  dialog.addEventListener('cancel',event=>event.preventDefault());
  document.addEventListener('close',show,true);
  new MutationObserver(render).observe(document.documentElement,{attributes:true,attributeFilter:['data-lang']});
  window.goCoreNotice = {
    async schedule(settings,wizardReady){
      if(state || completed || !settings) return;
      const version = String(settings.version || 'unknown');
      try {
        const saved = localStorage.getItem(key);
        if(saved===version+':go' || saved===version+':python'){completed=true;return;}
      } catch {}
      const current = state = {
        version,switchable:settings.gateway_upgrade_switchable===true,
        wizardEnabled:settings.gateway_wizard===true
      };
      await wizardReady;
      if(state===current){current.ready=true;show();}
    },
    reset(){
      state?.controller?.abort();
      state=null;
      completed=false;
      if(dialog.open) dialog.close();
    }
  };
})();

// Only submit fields edited here. Polls may update other settings while editing.
function createGoPolicies(el, tr, text, save){
  const group=el('Policies'), submit=el('PolicySave');
  const inputs=Array.from(group.querySelectorAll('input[type=checkbox]'));
  const edits=new Map();
  let saved={}, message='', polling=false;
  function update(){
    submit.disabled=polling || !edits.size;
    text('PolicyResult',tr(message || (edits.size?'修改尚未保存':'')));
  }
  for(const input of inputs) input.onchange=()=>{
    message='';
    if(input.checked===saved[input.name]) edits.delete(input.name);
    else edits.set(input.name,input.checked);
    update();
  };
  submit.onclick=()=>save(Object.fromEntries(edits));
  const state=value=>tr(value===true?'已开启':value===false?'已关闭':'未确认');
  return {
    lock(busy,reading){
      group.disabled=busy || !inputs.every(i=>typeof saved[i.name]==='boolean');
      polling=reading;
      update();
    },
    finish(ok,pending){
      if(ok) edits.clear();
      message=!ok?'无法确认保存结果，请刷新核对。':pending?'已保存，Go 重载失败，请重新加载配置。':'Go 策略已保存';
      text('PolicyResult',tr(message));
    },
    render(d){
      saved=d.go_options || {};
      const rt=d.runtime || {};
      for(const input of inputs){
        const key=input.name;
        input.checked=edits.get(key) ?? (saved[key]===true);
        const active=!rt.ok ? state(null) : rt.independent || rt.managed_panel
          ? state(rt[key]) : tr('当前内核不适用');
        const override=d.go_env?.[key];
        const env=typeof override==='boolean'?' · WB_'+key.toUpperCase()+'='+Number(override):'';
        text('_'+key,tr('当前生效')+' · '+active+env);
      }
      text('Loopback',state(d.panel_loopback_open));
      update();
    }
  };
}

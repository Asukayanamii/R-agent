(() => {
  const {register,api,workspace,editor,area,button,row,refresh,open}=window.taskPanel;
  const panels=new Map();
  let selected="preferences",form,tip;
  const path=name=>"/extensions/"+name;
  function add(name,label,compose,draw){
    const send=async(verb,body={})=>{
      const result=await api(path(name),{workspace:workspace(),thread:threadId||"",verb,body,confirm:true});
      await refresh();return result;
    };
    panels.set(name,{label,compose:()=>compose(form,send),draw:(item,items)=>draw(item,send,items)});
  }
  window.addLabPanel=add;
  function choose(name){
    selected=name;form.replaceChildren();tip.textContent="";
    panels.get(name).compose();
  }
  register("lab","进化中心",{
    compose(){
      const tabs=row();form=el("div");tip=el("small");
      editor.append(tabs,form,tip);
      for(const [name,p] of panels)tabs.append(button(p.label,async()=>{choose(name);await refresh();}));
      choose(selected);
    },
    load:()=>api(path(selected)+"?"+new URLSearchParams({workspace:workspace(),thread:threadId||""})),
    configure(data){form.hidden=!data.available;tip.textContent=data.available?"":"请在插件管理启用 "+selected;},
    draw:(item,i,items)=>panels.get(selected).draw(item,items)
  });
  add("preferences","偏好",(form,send)=>{
    const value=area("仅在本项目使用的偏好",250);
    form.append(value,button("添加并启用",async()=>{await send("add",{value:value.value});value.value="";}));
  },(p,send)=>{
    const card=el("article"),act=(text,verb)=>button(text,()=>send(verb,{id:p.id}));
    const actions=row(act(p.frozen?"解冻":"冻结",p.frozen?"thaw":"freeze"));
    if(!p.frozen)actions.append(act(p.enabled?"停用":"确认启用",p.enabled?"pause":"allow"),button("纠正",()=>{
      const value=prompt("修改后需重新确认",p.body);if(value)return send("edit",{id:p.id,value});
    }),button("删除",()=>{if(confirm("删除此偏好？"))return send("remove",{id:p.id});}));
    if(p.source!=="手动")actions.append(button("查看来源",()=>open(p.source)));
    card.append(el("small","",p.enabled?"已启用":"待确认"),el("p","",p.body),actions);
    return card;
  });
})();

(() => {
  const {button,row,open}=window.taskPanel;
  window.addLabPanel("experience","技能",(form)=>{
    form.append(el("small","","当前会话至少三个不同任务成功使用相同工具顺序后产生建议。保存后可跨会话使用。"));
  },(item,send,items)=>{
    const card=el("article"),actions=row(),act=(label,verb)=>button(label,()=>send(verb,{id:item.id}));
    card.append(el("strong","",item.steps.join(" → ")),el("p","",item.advice),
      el("small","",item.support+" 次 · "+(item.active?"使用中":item.saved?"已保存":"待审阅")));
    const source=el("details");
    source.append(el("summary","","来源回合"),el("p","",item.sources.join(" / ")),button("打开会话",()=>open(item.source)));
    if(!item.saved)actions.append(act("保存建议","save"));
    else actions.append(item.active?act("停用","disable"):act("采用","enable"),button("移除",()=>{if(confirm("删除技能记录？"))return send("remove",{id:item.id});}));
    const active=items.filter(s=>s.active);
    if(item.saved&&!item.active&&active.length){
      const select=el("select");
      for(const a of active)select.append(new Option(a.steps.join(" → "),a.id));
      actions.append(select,button("同题对照",()=>{
        if(confirm("使用真实模型对照两项技能，发送合成题和步骤名称，会产生模型费用。"))return send("duel",{id:item.id,prior:select.value});
      }));
    }
    if(item.duel){
      const d=item.duel, score=s=>s.passed+"/"+d.total+" · "+(s.tokens??"?")+" tokens · "+s.ms+" ms";
      card.append(el("p","","基线 "+d.prior.slice(0,8)+" "+score(d.baseline)+" ｜ 候选 "+score(d.candidate)+" · "+(d.win?"候选胜出":"保留基线")));
      if(d.win)actions.append(button(item.active?"回退对照版本":"晋级并停用基线",()=>send(item.active?"rollback":"promote",{id:item.id,version:d.version})));
    }
    if(item.source)card.append(source);
    card.append(actions);
    return card;
  });
})();

(() => {
  const {input,area,row,button}=window.taskPanel;
  addLabPanel("goals","长期目标",(form,send)=>{
    const goal=area("目标，如减少构建失败",800), n=input("失败次数","number"), minutes=input("授权分钟","number"), cap=input("费用上限","number");
    n.value=2;minutes.value=30;cap.value=0;
    form.append(goal,row("新增失败数",n,"授权分钟",minutes,"费用上限",cap,button("开始监听",async()=>{
      await send("add",{goal:goal.value,threshold:+n.value,minutes:+minutes.value,cap:+cap.value});goal.value="";
    })),el("small","","默认只提醒。正预算可授权一次后台分析。已派发任务请在任务模板和后台任务中单独停止。"));
  },(g,send)=>{
    const card=el("article"),actions=row();
    const state={watch:g.authorized?"已授权一次分析":"仅监听",alert:"建议核查失败记录",sent:"已派发 "+g.recipe.slice(0,8),paused:"已暂停"};
    card.append(el("strong","",g.goal),el("p","",state[g.state]+" · 失败 "+g.failures+"/"+g.threshold));
    function act(label,verb,question){
      actions.append(button(label,()=>{if(!question||confirm(question))return send(verb,{id:g.id});}));
    }
    if(g.state==="watch"){
      if(g.cap&&!g.authorized)act("授权一次分析","arm","未来 "+g.minutes+" 分钟达到阈值时，启动一次后台任务？费用上限 "+g.cap+"，工具权限与普通任务相同。");
      act("暂停","pause");
    }else act("重新计数","reset","从现在开始重新统计？已有任务不受影响。");
    act("移除","remove","移除监听？已派发任务不受影响。");
    card.append(actions);return card;
  });
})();

(() => {
  const {row,input,area,button}=window.taskPanel;
  window.addLabPanel("council","专家议会",(form,send)=>{
    const topic=area("议题、已知证据与决策标准",1200),roles=input("2 至 4 个角色，用逗号分隔");
    roles.value="架构师,测试工程师,产品负责人";
    form.append(topic,row(roles,button("开始讨论",async()=>{
      const names=roles.value.split(/[,，]/).map(r=>r.trim());
      if(!confirm("将发送议题与角色给当前模型，预计 "+(names.length*2+1)+" 次请求。不会调用工具，讨论记录保存到当前项目。"))return;
      await send("start",{topic:topic.value,roles:names});
    },"primary")));
  },(d,send)=>{
    const card=el("article");
    card.append(el("strong","",d.topic),el("p","",d.decision),el("small","",d.calls+" 次请求 · "+d.tokens+" tokens"));
    for(const [role,text] of Object.entries(d.proposals)){
      const detail=el("details");
      detail.append(el("summary","",role),el("p","",text),el("p","","质询 · "+d.objections[role]));card.append(detail);
    }
    card.append(button("删除讨论",()=>{if(confirm("删除此记录？"))return send("remove",{id:d.id});}));
    return card;
  });
})();

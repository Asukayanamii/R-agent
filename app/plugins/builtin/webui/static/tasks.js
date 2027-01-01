(() => {
  const $ = id => document.getElementById(id);
  const dialog=$("tasks"), editor=$("taskComposer"), list=$("taskItems"), tabs=$("taskTabs"), error=$("taskError");
  const labels={timeout:"执行超时",queued:"排队中",held:"已暂停",running:"执行中",paused:"暂停中",cancelled:"已取消",interrupted:"已中断",done:"已完成",pending:"等待确认",partial:"部分完成",limited:"达到预算",error:"失败"};
  let root, view, events, version=0, last;
  async function api(path="",data,method) {
    const response=await fetch("/chat/tasks"+path,{method:method || (data?"POST":"GET"),
      headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
    const body=await response.json();
    if (!response.ok || body.code) throw Error(body.message || body.detail?.[0]?.msg || "操作失败");
    return body.data;
  }
  function button(title,fn,cls=""){
    const b=el("button",cls,title);
    b.onclick=async()=>{
      b.disabled=true; error.textContent="";
      try { await fn(); } catch(e){error.textContent=e.message;} finally{b.disabled=false;}
    };
    return b;
  }
  const row=(...nodes)=>{const r=el("div","taskActions");r.append(...nodes);return r;};
  function input(label,type="text"){
    const node=el("input");node.type=type;node.placeholder=label;node.setAttribute("aria-label",label);return node;
  }
  function area(label,max=16000){
    const text=el("textarea");text.placeholder=label;text.maxLength=max;text.setAttribute("aria-label",label);return text;
  }
  async function open(id){
    if(busy) throw Error("请先等待当前会话结束");
    dialog.close();await loadThreads();await openThread(id);
  }
  function compose(note){
    editor.replaceChildren();
    if(view==="jobs"){
      const goal=area("描述要完成的任务，例如检查最近提交并列出缺少的测试");
      const due=input("预约执行时间","datetime-local");
      const cost=el("small");
      cost.id="taskBudget";
      const number=(label,min,max,value)=>Object.assign(input(label,"number"),{min,max,value});
      const minutes=number("单次时限（分钟）",0,1440,0);
      const total=number("总次数",1,30,1), delay=number("间隔分钟",1,10080,60);
      const repeat=row(el("small","","总次数"),total,el("small","","间隔分钟"),delay);
      repeat.id="repeatOptions";repeat.hidden=true;
      const options=el("details");
      options.append(el("summary","","执行限制和重复计划"),row(el("small","","单次时限（分钟，0 不限）"),minutes),repeat);
      editor.append(cost,goal,options,row(el("small","","本地时间"),due,button("添加任务",async()=>{
        const count=repeat.hidden?1:Number(total.value);
        if(count>1 && !confirm("正常结束后间隔 "+delay.value+" 分钟继续，总计最多 "+count+" 次。每次都可能产生模型费用。确认？"))return;
        await api("",{workspace:root,goal:goal.value,total:count,delay:Number(delay.value),minutes:Number(minutes.value),confirm_repeat:count>1,due:due.value?new Date(due.value).toISOString():null,route:$("modelRoute").value});
        goal.value="";due.value="";total.value=1;minutes.value=0;await refresh();
      },"primary")),el("small","","时间留空即排队。应用运行时执行，需审批时请打开会话。暂停在下一步生效。"));
    } else if(view==="notes"){
      const body=area("记录架构、约定、已确认的决策或踩坑经验",1200);
      const category=el("select");category.setAttribute("aria-label","记忆分类");
      for(const name of ["架构","约定","决策","经验"]) category.append(el("option","",name));
      if(note){body.value=note.body;category.value=note.category;}
      const source=input("可选来源文件，填写项目相对路径");source.value=note?.source||"";source.id="noteSource";
      editor.append(body,source,row(category,button(note?"更新记忆":"保存并启用",async()=>{
        if(note?.source&&!confirm("确认已核对来源文件？保存将按当前版本重新绑定，留空会解除绑定。"))return;
        await api("/notes",{workspace:root,source:source.value.trim(),id:note?.id||"",body:body.value,category:category.value,enabled:note?!!note.enabled:true});
        compose();await refresh();
      },"primary")),el("small","","启用的记忆会随本项目对话发送给模型，最多 20 条、合计 4800 字符。请勿填写密钥。"));
      if(note)editor.append(button("放弃编辑",()=>compose()));
    } else views[view].compose();
  }
  function draw(item){
    const card=el("article"), actions=row();
    if(view==="notes"){
      card.append(row(el("span","state",item.category),el("small","",item.enabled?"已启用":"已停用")),el("p","",item.body));
      if(item.source)card.append(el("small","",item.source+(item.stale?" · 来源已变更或无法验证，暂停引用":" · 已核验")));
      actions.append(button("编辑",()=>compose(item)),button(item.enabled?"停用":"启用",async()=>{
        await api("/notes",{...item,source:undefined,enabled:!item.enabled,workspace:root});await refresh();
      }),button("删除",async()=>{
        if(!confirm("删除这条项目记忆？"))return;
        await api("/notes/"+item.id+"?"+new URLSearchParams({workspace:root}),undefined,"DELETE");compose();await refresh();
      }));
    } else {
      const s=item.status;
      card.append(row(el("span","state",labels[s]||s),el("small","",new Date(item.due*1000).toLocaleString())),el("p","",item.goal));
      if(item.total>1)card.append(el("small","","计划 "+item.step+" / "+item.total+" · 间隔 "+item.delay+" 分钟"+(!item.scheduling && s==="queued"?" · 请启用 schedule 插件":"")));
      if(item.minutes)card.append(el("small","","单次时限 "+item.minutes+" 分钟"));
      if(s==="pending")card.append(el("small","","打开会话完成审批后才能继续。"));
      const action=(title,verb)=>button(title,async()=>{
        await api("/"+item.id+"/"+verb,{});await refresh();
      });
      if(["held","paused"].includes(s)) actions.append(action("继续","resume"));
      if(["running","queued"].includes(s)) actions.append(action("暂停","pause"));
      if(["held","queued","running","paused"].includes(s)) actions.append(action("取消","cancel"));
      if(!["queued","held","cancelled","running","paused"].includes(s))actions.append(button("打开会话",()=>open(item.id)));
    }
    card.append(actions);return card;
  }
  const views={};
  async function refresh(){
    const stamp=++version;
    const data=views[view]?.load ? await views[view].load() : await api("?"+new URLSearchParams({workspace:root,view,thread:threadId||""}));
    if(stamp!==version||!dialog.open)return;
    if(view==="jobs"){
      $("repeatOptions").hidden=!data.scheduling;
      for(const job of data.jobs)job.scheduling=data.scheduling;
    }
    const items=data[view]||[], key=JSON.stringify(items);
    if(key!==last) {
      last=key;list.replaceChildren(...items.map(views[view]?.draw || draw));
      if(!items.length)list.append(el("small","",view==="notes"?"还没有项目记忆。":"这里还没有记录。"));
    }
    if(view==="jobs" && $("taskBudget")){
      $("taskBudget").textContent=(data.budget||[]).map(b=>
        b.stage+" · 本月 "+b.tokens+" tokens · 今日费用 "+(b.today??"未知")+" / 本月 "+(b.month??"未知")+
        (b.uncertain?" · "+b.uncertain+" 次未精确结算":"")).join("　");
    }
    if(view==="notes"&&$("noteSource"))$("noteSource").hidden=!data.note_evidence&&!$("noteSource").value;
    views[view]?.configure?.(data);
  }
  async function show(name){
    view=name; last=null; error.textContent="";
    for(const b of tabs.children)b.setAttribute("aria-pressed",String(b.dataset.view===view));
    list.replaceChildren();compose();await refresh();
  }
  tabs.onclick=e=>{if(e.target.dataset.view)show(e.target.dataset.view).catch(e=>error.textContent=e.message);};
  $("tasksBtn").onclick=()=>{
    root=activeWorkspace()||defaultWs?.path||"";
    events?.close();
    events=new EventSource("/chat/tasks/events");
    events.onmessage=()=>refresh().catch(e=>error.textContent=e.message);
    $("taskRoot").textContent=root;dialog.showModal();show("jobs").catch(e=>error.textContent=e.message);
  };
  $("tasksClose").onclick=()=>dialog.close();
  dialog.onclose=()=>{events?.close();version++;};
  function register(name,label,panel){
    if(!/^[a-z][a-z0-9_]+$/.test(name)||name in views||["jobs","notes"].includes(name))throw Error("面板名称冲突");
    const tab=el("button","",label);tab.dataset.view=name;
    views[name]=panel;tabs.append(tab);
    return ()=>{tab.remove();delete views[name];if(view===name)show("jobs").catch(e=>error.textContent=e.message);};
  }
  window.taskPanel={register,show,labels,api,editor,input,area,button,row,refresh,open,views,workspace:()=>root};
})();

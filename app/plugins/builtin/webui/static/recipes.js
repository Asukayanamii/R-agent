(() => {
  const {register,api,workspace,editor,row,area,button,refresh,open}=window.taskPanel;
  const names={waiting:"等待",running:"已派发",done:"完成",failed:"失败",skipped:"已跳过",approval:"等待审批",retry:"需核对失败",cancelled:"已取消",approved:"已确认"};
  const sample={name:"项目检查",minutes:30,repeat:1,max_cost:0,steps:[
    {goal:"只读检查当前项目的目录结构和测试入口"},
    {goal:"检查项目测试覆盖并列出遗漏，不执行修改",after:[1],approval:true}
  ]};
  let source,start,notice;
  async function send(action,key,body={}){
    await api("/recipes",{workspace:workspace(),action,key,body,confirm:true});await refresh();
  }
  function draw(item){
    const spec=item.spec,card=el("article"), actions=row();
    const terminal=["done","failed","cancelled"].includes(item.phase);
    card.append(row(el("strong","",spec.name),el("span","state",names[item.phase]),
      el("small","",item.iteration+" / "+spec.repeat+" 轮 · "+(item.active?"已授权":terminal?"已结束":"已暂停"))));
    spec.steps.forEach((step,i)=>{
      const deps=step.after.length?" ← "+step.after.join(","):"";
      card.append(el("p","",(i+1)+deps+" · "+names[item.states[i]]+" · "+step.goal));
    });
    const log=el("details");
    log.append(el("summary","","派发记录 · "+item.report.length));
    for(const r of item.report)log.append(row(button("第 "+r.iteration+" 轮 · 步骤 "+r.index+" · "+r.status,()=>open(r.job))));
    card.append(log);
    actions.append(button("复用模板",()=>{source.value=JSON.stringify(spec,null,2);source.focus();}));
    if(!terminal){
      const verb=item.active?"pause":item.phase==="approval"?"approve":item.phase==="retry"?"retry":"resume";
      const label={pause:"暂停派发",approve:"批准下一步",retry:"重新派发",resume:"重新授权"}[verb];
      actions.append(button(label,async()=>{
        const warning=verb==="retry"?"请先核对上次副作用，确认可以再次执行。":"";
        if(confirm(label+"？"+warning+"已运行的任务需单独停止。\n"+JSON.stringify(spec,null,2)))
          await send(verb,item.id,{index:item.index,iteration:item.iteration,job:item.report.at(-1)?.job});
      }),button("终止流程",async()=>{
        if(confirm("停止后续派发？已经运行的任务需在后台任务中单独停止。"))await send("cancel",item.id);
      }));
    }
    card.append(actions);return card;
  }
  register("recipes","任务模板",{
    draw,
    compose(){
      source=area("JSON 任务模板",24000);
      source.value=JSON.stringify(sample,null,2);source.rows=7;
      notice=el("small");
      start=button("确认并启动",async()=>{
        let spec;
        try{spec=JSON.parse(source.value);}catch{throw Error("请检查 JSON 格式");}
        if(!confirm("确认按以下模板依次派发独立任务？模型调用可能产生费用。max_cost 为 0 时只使用已有预算限制。工具仍需原有审批。\n"+workspace()+"\n"+JSON.stringify(spec,null,2)))return;
        await send("start","",spec);
      },"primary");
      start.disabled=true;editor.append(source,row(start),notice);
    },
    configure(data){
      start.disabled=!data.available;
      notice.textContent=data.available?"每项独立会话。重启后重新授权。可设置 delay_minutes、watch 和 max_cost，详见工程工作台文档。":"请先启用 workflows 预置插件。";
    }
  });
})();

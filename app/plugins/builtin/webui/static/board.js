(() => {
  const {register,editor,row,button,api,open,refresh,workspace,labels}=window.taskPanel;
  const phases={waiting:"等待依赖",issue:"准备",develop:"开发",review:"审查",failed:"验证失败",committed:"已提交",pr:"待合并",merged:"已合并",job:"后台任务"};
  let top;
  function metric(value,label) {
    const cell=el("div","metric");
    cell.append(el("strong","",String(value)),el("small","",label));
    return cell;
  }
  function draw(item) {
    const card=el("article"), head=row();
    head.append(el("span","state",phases[item.phase]||item.phase),el("small","",labels[item.status]||item.status||""));
    if(item.index)head.append(el("small","","组 "+item.group+" · "+(item.upstream.length?item.upstream.join(", ")+" → ":"")+item.index+" · "+item.role));
    if(item.verdict)head.append(el("strong","",item.verdict));
    card.append(head,el("p","",item.goal));
    if(item.merged||item.tree)card.append(el("small","","版本 "+(item.merged||item.tree)+" · 修复 "+item.repairs+" 次"));
    if(item.tools){
      const line=row(el("small","",(item.ms??0)+" ms · "+(item.tokens??"—")+" tokens · 费用 "+(item.cost??"未知")));
      if(item.window){
        const meter=document.createElement("meter");
        meter.min=0;meter.max=item.window;meter.value=item.estimated;
        meter.setAttribute("aria-label","上下文占用");line.append(meter,el("small","",item.estimated+" / "+item.window));
      }
      card.append(line);
      if(item.tools.length){
        const details=el("details");
        details.append(el("summary","","最近工具调用"));
        for(const t of item.tools)details.append(el("p","",t.name+" · "+(t.ok?"成功":"未完成")+" · "+(t.ms??0)+" ms"));
        card.append(details);
      }
    }
    if(item.job)card.append(row(button("查看会话",()=>open(item.job))));
    return card;
  }
  register("board","工程工作台",{
    draw,
    compose(){top=el("div");editor.append(top);},
    configure(data){
      const root=workspace(), items=data.board;
      const metrics=el("div","boardMetrics");
      metrics.append(metric(items.filter(x=>x.status==="running").length,"正在执行"),
        metric(items.filter(x=>x.phase==="merged").length,"已合并"),
        metric(data.pending.length,"待核对"),
        metric(data.budget.reduce((sum,x)=>sum+x.tokens,0).toLocaleString(),"本月 tokens"));
      top.replaceChildren(metrics,row(el("small","","最近 50 条工作流及 20 条后台任务"),button("刷新",refresh)));
      for(const effect of data.pending){
        const resolve=done=>async()=>{
          if(!confirm("请先独立核对实际结果。"+(done?"确认已执行，保留防重记录？":"确认没有执行，允许再次尝试？")))return;
          await api("/operations/"+effect.id+"?"+new URLSearchParams({workspace:root,done}),{confirm:true});
          await refresh();
        };
        top.append(row(el("small","",effect.kind+" · "+effect.stamp+" UTC · "+effect.id.slice(0,8)),
          button("已执行",resolve(true)),button("未执行",resolve(false))));
      }
    }
  });
})();

(() => {
  const {views,labels,api,workspace,area,editor,button,row,refresh,open}=window.taskPanel;
  const phases={issue:"已建 Issue",develop:"开发",failed:"验证失败",review:"独立审查",committed:"已提交",pr:"等待合并",merged:"已合并"};
  function link(url,text){
    const a=el("a","state",text);a.href=url;a.target="_blank";a.rel="noopener noreferrer";return a;
  }
  views.flows={
    compose(){
      const goal=area("说明开发目标和验收标准",2000);
      const create=button("创建 Issue 并开发",async()=>{
        if(!goal.value.trim() || !confirm("在当前仓库的 GitHub origin 发布上面的目标作为 Issue，并在新工作树启动任务？"))return;
        await api("/flows/new",{workspace:workspace(),goal:goal.value,confirm:true});
        goal.value="";await refresh();
      },"primary");
      editor.append(goal,row(create),el("small","","从干净的目标分支启动。GitHub 需配置 AGENT_GITHUB=1 和 gh。发布前请在独立工作树核对实际变更。"));
    },
    draw(item){
      const card=el("article"), actions=row(), base="https://github.com/"+item.repo;
      const head=row(el("span","state",phases[item.phase]),el("small","",labels[item.status]||""));
      if(item.issue)head.append(link(base+"/issues/"+item.issue,"Issue #"+item.issue));
      if(item.pr)head.append(link(base+"/pull/"+item.pr,"PR #"+item.pr));
      card.append(head,el("p","",item.goal),el("small","",item.path));
      if(item.log)card.append(el("p","",item.log));
      if(item.job)actions.append(button("查看会话",()=>open(item.job)));
      const act=(name,verb,warning)=>button(name,async()=>{
        if(!confirm(warning+"\n"+item.path))return;
        await api("/flows/"+item.id+"/"+verb,{confirm:true});await refresh();
      });
      if(!["running","pending","queued","paused","held"].includes(item.status)){
        if(["issue","develop","failed","review"].includes(item.phase))
          actions.append(act("继续开发","repair","将反馈交给新的开发会话？"));
        if(["develop","failed","review"].includes(item.phase))
          actions.append(act("测试并审查","verify","暂存此工作树变更、运行项目测试脚本并将差异发送给审查模型？"));
        if(item.phase==="committed" || (item.phase==="review" && item.status==="done"))
          actions.append(act("提交并发布 PR","publish","已检查所有变更，同意推送到 "+item.repo+" 并发布 PR？"));
        if(item.phase==="pr")actions.append(act("自审并合并","merge","确认已人工自审，发布审查留言并合并至 "+item.base+"？"));
      }
      card.append(actions);return card;
    }
  };
})();

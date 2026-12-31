(() => {
  const {views,labels,api,workspace,area,editor,button,row,refresh,open}=window.taskPanel;
  const phases={waiting:"等待依赖",issue:"已建 Issue",develop:"开发",failed:"验证失败",review:"独立审查",committed:"已提交",pr:"等待合并",merged:"已合并"};
  function link(url,text){
    const a=el("a","state",text);a.href=url;a.target="_blank";a.rel="noopener noreferrer";return a;
  }
  views.flows={
    configure(data){
      this.compare.hidden=!data.alternatives;
      this.planning.hidden=!data.planning;
      const o=data.outcomes;
      this.stats.textContent=o?"累计 "+o.flows+" 个流程 · 验证失败 "+o.failures+" 次 · 修复 "+
        o.repairs+" 次 · PR "+o.published+" · 已合并 "+o.merged:"";
    },
    compose(){
      const goal=area("说明开发目标和验收标准",2000);
      const create=button("创建 Issue 并开发",async()=>{
        if(!goal.value.trim() || !confirm("在当前仓库的 GitHub origin 发布上面的目标作为 Issue，并在新工作树启动任务？"))return;
        await api("/flows/new",{workspace:workspace(),goal:goal.value,confirm:true});
        goal.value="";await refresh();
      },"primary");
      const plan = this.planning = el("details");
      plan.hidden=true;
      const contract=area("共享接口与验收约定",1200);
      const mapping=area("每行对应一个目标，格式为 依赖序号 | 建议路径。多项用逗号分隔，留空表示无。例 1,2 | app/api,tests",1200);
      const suggest=button("生成分工草案",async()=>{
        const original=goal.value, root=workspace();
        if(!original.trim() || !confirm("向主模型发送上方目标，生成可编辑计划？将产生一次请求，不会直接启动任务。"))return;
        const draft=await api("/flows/plan",{workspace:root,goal:original,confirm:true});
        if(!goal.isConnected || root!==workspace() || original!==goal.value)return;
        goal.value=draft.goals.join("\n");
        contract.value=draft.contract;
        mapping.value=draft.depends.map((deps,i)=>deps.join(",")+" | "+draft.scopes[i].join(",")).join("\n");
      });
      const roles=area("按目标逐行填写可选角色 planner、researcher、developer、tester、reviewer、integrator。角色只影响分工，不改变权限。",120);
      plan.append(el("summary","","本地协作依赖与路径"),suggest,contract,mapping,roles);
      const team=button("本地并行开发",async()=>{
        const goals=goal.value.split("\n").map(g=>g.trim()).filter(Boolean);
        if(!goals.length || goals.length>4)throw Error("请每行填写一个目标，最多四项");
        if(!confirm("为 "+goals.length+" 个目标安排本地开发？声明路径重叠的目标将按顺序等待上游合并，未声明路径的任务无法预判冲突。"))return;
        const options={};
        if(!plan.hidden && (contract.value.trim() || mapping.value.trim() || roles.value.trim())){
          if(roles.value.trim())options.roles=roles.value.trim().split("\n").map(s=>s.trim()||"developer");
          options.contract=contract.value.trim();
          const lines=mapping.value.split("\n");
          if(lines.length>goals.length)throw Error("依赖行不能多于目标行");
          const parse=(i,n)=>(lines[i]?.split("|")[n]||"").split(",").map(x=>x.trim()).filter(Boolean);
          options.depends=goals.map((_,i)=>parse(i,0).map(Number));
          options.scopes=goals.map((_,i)=>parse(i,1));
        }
        await api("/flows/team",{workspace:workspace(),goals,...options,confirm:true});
        roles.value=mapping.value=contract.value="";
        goal.value="";await refresh();
      });
      this.compare=button("并行比较方案",async()=>{
        const goals=goal.value.split("\n").map(g=>g.trim()).filter(Boolean);
        const contract=prompt("每行一个方案。输入所有方案的共同目标与验收标准");
        if(!contract||!confirm("将分别启动独立工作树，产生模型费用。请逐个验证，最终手动选择一个合并。"))return;
        await api("/flows/team",{workspace:workspace(),goals,contract,alternatives:true,confirm:true});
        goal.value="";await refresh();
      });
      this.compare.hidden=true;
      this.stats=el("small");
      editor.append(this.stats,goal,plan,row(team,this.compare,create),el("small","","本地模式每行一个独立目标，最多四项，同时开发两项。原工作区只在确认合并后更新。"),el("small","","从干净的目标分支启动。GitHub 需配置 AGENT_GITHUB=1 和 gh。发布前请在独立工作树核对实际变更。"));
    },
    draw(item){
      const card=el("article"), actions=row(), base="https://github.com/"+item.repo;
      const head=row(el("span","state",phases[item.phase]),el("small","",labels[item.status]||""));
      if(item.verdict)head.append(el("span","state",item.verdict==="PASS"?"审查通过":"需修复"));
      if(!item.repo)head.append(el("small","","本地 · "+item.branch));
      if(item.issue)head.append(link(base+"/issues/"+item.issue,"Issue #"+item.issue));
      if(item.pr)head.append(link(base+"/pull/"+item.pr,"PR #"+item.pr));
      card.append(head,el("p","",item.goal),el("small","",item.path));
      if(item.comparison){
        const c=item.comparison;
        card.append(el("p","","比较组 "+item.plan.team.slice(0,8)+" · 验证进度 "+c.score+"/3 · 组内最高 "+c.best+" · 修复 "+(item.repairs||0)+" 次"),el("small","",item.plan.contract));
      }
      const steps=["开发","验证","审查","提交",item.repo?"发布":"集成","合并"];
      const current={waiting:-1,issue:0,develop:0,failed:1,review:2,committed:3,pr:4,merged:5}[item.phase];
      const track=el("ol","flowTrack");
      track.setAttribute("aria-label","开发阶段");
      steps.forEach((label,i)=>{
        const stage=el("li",item.phase==="merged"||i<current?"passed":i===current?"current":"",label);
        if(i===current)stage.setAttribute("aria-current","step");
        track.append(stage);
      });
      card.append(track);
      if(item.plan){
        card.append(el("small","","目标 "+item.plan.index+" · 等待 "+(item.plan.upstream.join(", ")||"无")));
        if(item.plan.role)card.append(el("small","",item.plan.role+" · "+item.plan.responsibility));
        for(const evidence of item.plan.handoff||[])card.append(el("small","","上游 "+evidence.index+" · "+evidence.commit.slice(0,12)));
        if(item.plan.role&&item.phase==="waiting"&&!item.automation?.running){
          const select=el("select");
          for(const role of ["planner","researcher","developer","tester","reviewer","integrator"])select.append(el("option","",role));
          select.value=item.plan.role;
          actions.append(select,button("调整分工",async()=>{
            if(!confirm("确认将等待中的目标分配给 "+select.value+"？"))return;
            await api("/flows/"+item.id+"/role",{role:select.value,expected:item.plan.role,confirm:true});await refresh();
          }));
        }
        if(item.plan.overlaps.length)card.append(el("p","","与目标 "+item.plan.overlaps.join(", ")+" 的建议路径有重叠，已按依赖顺序安排"));
      }
      if(item.log)card.append(el("p","",item.log));
      if(item.job)actions.append(button("查看会话",()=>open(item.job)));
      const act=(name,verb,warning)=>button(name,async()=>{
        if(!confirm(warning+"\n"+item.path))return;
        await api("/flows/"+item.id+"/"+verb,{confirm:true,job:item.job});await refresh();
      });
      const auto=(mode,label)=>button(label,async()=>{
        const {root,repo,base,branch,start,job}=item;
        const upstream=item.phase==="waiting"?item.plan.depends:[];
        if(mode!=="stop"){
          const effect={integrate:"审查通过后自动提交并快进本地目标分支。基线前移会先合成并重测，遇到冲突停止。",review:"审查后停止",publish:"通过后提交、推送并创建 PR",merge:"通过后提交、推送、创建 PR、自审留言并合并"}[mode];
          if(!confirm([effect,...(upstream.length?["上游 "+item.plan.upstream.join(", ")+" 合并后在最新基线上自动创建工作树并启动此目标，等待时间计入本次授权。"]:[]),repo||root,branch+" → "+base+" @ "+start.slice(0,10),
            "本次授权 30 分钟内暂存变更，执行工作树中的测试或构建脚本，并发送差异给审查模型。",
            "最多修复两轮、20 个文件、1500 行。失败或审批时等待人工处理。"].join("\n")))return;
        }
        await api("/flows/"+item.id+"/automation",{mode,confirm:true,root,repo,base,branch,start,job,upstream});
        await refresh();
      });
      if(item.checkpoint)card.append(el("small","","已从 "+phases[item.checkpoint.phase]+" 接续 · "+item.checkpoint.tree.slice(0,10)));
      if(item.recovery)card.append(el("small","",item.recovery.kind+" · 同类反馈 "+item.recovery.repeat+" 次 · "+item.recovery.steps));
      if(item.automation?.detail)card.append(el("p","",item.automation.detail));
      if(item.automation?.running)actions.append(auto("stop","停止自动推进"));
      else if(item.automation && ["waiting","develop","review","failed"].includes(item.phase)){
        actions.append(auto("review","自动验证修复"));
        if(item.repo)actions.append(auto("publish","自动至 PR"),auto("merge","自动至合并"));
        else if(!item.plan?.alternative)actions.append(auto("integrate","自动至本地集成"));
      }
      if(!item.automation?.running && !["running","pending","queued","paused","held"].includes(item.status)){
        if(item.automation&&!item.repo&&item.status==="interrupted"&&["develop","review"].includes(item.phase))
          actions.append(act("接续中断任务","resume","核验原分支及现有差异，暂存最多 20 个文件、1500 行，重跑项目测试并发送差异给新审查会话？不会自动合并。"));
        if(item.phase==="waiting")actions.append(act("启动下游","activate","核验上游合并记录，在当前基线开始开发？"));
        if(["issue","develop","failed","review"].includes(item.phase))
          actions.append(act("继续开发","repair","将反馈交给新的开发会话？"));
        if(["develop","failed","review"].includes(item.phase))
          actions.append(act("测试并审查","verify","暂存此工作树变更、运行项目测试脚本并将差异发送给审查模型？"));
        if(item.phase==="committed" || (item.phase==="review" && item.status==="done" && item.verdict==="PASS"))
          actions.append(item.repo ? act("提交并发布 PR","publish","已检查所有变更，同意推送到 "+item.repo+" 并发布 PR？")
            : act("本地合并","integrate","已核对差异，同意提交并快进 "+item.base+"？如果基线已前移，会先在独立工作树合并并重新执行测试。"));
        if(item.phase==="pr")actions.append(act("自审并合并","merge","确认已人工自审，发布审查留言并合并至 "+item.base+"？"));
      }
      card.append(actions);return card;
    }
  };
})();

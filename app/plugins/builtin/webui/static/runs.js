/* 运行记录只回放已保存的时序，时间轴和分支都不会重新执行工具。 */
(() => {
  const $ = id => document.getElementById(id);
  const panel = $("runPanel"), detail = $("runDetail"), nav = $("runList"), notice = $("runAlert");
  const labels = {done:"已完成", partial:"部分完成", pending:"待确认", limited:"已暂停", cancelled:"已取消", error:"失败"};
  const ms = n => n < 1000 ? n + " ms" : (n / 1000).toFixed(2) + " s";
  const percent = (n,d) => d ? Math.round(100 * n / d) + "%" : "—";
  let session, generation = 0;
  function showError(error) {
    notice.textContent = error.message || String(error);
    notice.hidden = false;
  }
  async function request(path, payload) {
    const response = await fetch("/chat/runs" + path, payload ? {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({thread_id:session, ...payload})
    } : {});
    const body = await response.json();
    if (!response.ok || body.code) throw Error(body.message || "操作失败");
    return body.data;
  }
  function button(text, work, cls = "action") {
    const b = el("button", cls, text);
    b.onclick = async () => {
      notice.hidden = true;
      b.disabled = true;
      try { await work(); } catch (error) { showError(error); }
      finally { b.disabled = false; }
    };
    return b;
  }
  function row(title, ...items) {
    const r = el("div", "line");
    r.append(el("strong", "", title), ...items);
    return r;
  }
  function block(name, ...items) {
    const box = el("div", "block");
    box.append(row(name, ...items));
    detail.append(box);
    return box;
  }
  const meta = text => el("p", "meta", text);
  function confirmAction(label, message, action) {
    const line = row(message, button("取消", () => line.remove()),
      button("确认" + label, async () => { await action(); line.remove(); }, "action warn"));
    notice.hidden = false;
    notice.replaceChildren(line);
  }
  function timeline(run) {
    const spans = run.spans;
    const box = block("执行时间线", el("span","meta","模型 · 蓝　工具 · 绿　重试 / 摘要 · 黄"));
    if (!spans.length) return box.append(meta("本轮没有记录到执行步骤。"));
    const rows = [];
    for (const s of spans) {
      const line = el("div","step");
      const track = el("div","track");
      const bar = el("div","band " + (s.ok ? s.kind : "failed") + "Band");
      const scale = Math.max(1, run.duration_ms);
      bar.style.marginLeft = (100 * s.start_ms / scale) + "%";
      bar.style.width = (100 * s.duration_ms / scale) + "%";
      track.append(bar);
      line.title = s.name + " · +" + ms(s.start_ms) + (s.ok ? "" : " · 未完成") +
        (s.ttft_ms != null ? " · 首片 " + ms(s.ttft_ms) : "") +
        (s.input_tokens ? " · 输入 " + s.input_tokens + " · 输出 " + s.output_tokens : "");
      line.append(el("span","",s.name), track, el("span","",ms(s.duration_ms)));
      rows.push(line);
      box.append(line);
    }
    const slider = el("input","replay");
    slider.type = "range";
    slider.min = 1; slider.max = spans.length; slider.value = spans.length;
    slider.setAttribute("aria-label", "回放到指定步骤");
    const caption = meta("");
    slider.oninput = () => {
      rows.forEach((line,i) => line.style.opacity = i < slider.value ? 1 : .18);
      caption.textContent = "回放 " + slider.value + "/" + spans.length + "　" + rows[slider.value - 1].title;
    };
    slider.oninput();
    box.append(slider, caption);
  }
  async function files(run, stamp) {
    if (!run.files?.length) return;
    const box = block("文件变更");
    function action(path, undo) {
      const name = undo ? "撤销" : "接受";
      return button(name + (path ? "" : "全部"), () => {
        const commit = async () => {
          await request("/files", {run_id:run.id, path, action:undo ? "undo" : "accept"});
          await refresh(run.id);
        };
        confirmAction(name, (path || "本轮未处理的全部文件") +
          (undo ? " 将恢复到修改前，后续改动会阻止撤销。" : " 将保留当前版本，之后无法从这里撤销。"), commit);
      }, undo ? "action warn" : "action");
    }
    if (run.files.some(f => !f.decision)) box.firstChild.append(action(null,false), action(null,true));
    box.append(button(run.pinned?"取消固定":"固定快照",async()=>{
      await request("/files",{run_id:run.id,action:run.pinned?"unpin":"pin"});await refresh(run.id);
    }));
    if(run.task_id && run.files.some(f=>!f.decision))box.append(button("撤销整个任务",()=>confirmAction("撤销",
      "跨审批撤销该任务的全部内置文件修改，若版本不连续则停止。",async()=>{
        await request("/files",{run_id:run.id,action:"undo_task"});await refresh(run.id);
      })));
    box.append(meta("仅含工作区内置文件工具的变更。命令和外部工具的写入不在此列。"));
    const changes = await request("/diff?" + new URLSearchParams({thread_id:session,run_id:run.id}));
    if (generation !== stamp) return;
    for (const f of changes) {
      const card = el("div","file");
      const heading = row(f.path);
      if (f.decision) heading.append(meta(f.decision === "undo" ? "已撤销" : "已接受"));
      else heading.append(action(f.path,false), action(f.path,true));
      card.append(heading, renderDiff(f.diff) || meta(f.created ? "新增文件" : "未显示文本差异"));
      box.append(card);
    }
  }
  function evaluation(data) {
    const e = data.evaluation, active = data.guidance;
    const box = block("策略评估");
    box.append(meta("历史基线　Git 命令 " + e.git + "　单次读取 " + e.reads + "　重复调用 " + e.repeats));
    const describe = r => r.count + " 轮 · 中位 " + r.calls + " 次模型调用 · " + ms(r.ms) + " · " + r.tokens + " tokens · 异常 " + r.errors;
    if (e.before) box.append(meta("默认　" + describe(e.before)));
    for (const c of e.cohorts || []) box.append(meta("采用「"+c.advice+"」　"+describe(c.metrics)));
    const errors=Object.entries(e.failures||{}).map(([k,n])=>k+" "+n+" 轮");
    if(errors.length)box.append(meta("异常线索　"+errors.join(" · ")));
    if(e.after)box.append(meta("按采用的建议分组，对照仅反映已有回合，不证明因果。"));
    box.append(el("p","", active || e.proposal || "当前没有重复调用或集中查询需要调整。"));
    if (e.outcomes) {
      const o=e.outcomes;
      if(e.versions?.length){
        const history=el("details");
        history.append(el("summary","","建议验证历史 · "+e.versions.length));
        for(const v of e.versions){
          history.append(meta(v.checked+" UTC · "+v.model+" · "+v.version+" · 得分 "+v.baseline+" → "+v.candidate+" / "+v.total+" · "+(v.tokens??"未知")+" tokens · "+v.samples+" 条任务证据"));
          if(v.candidate>=v.baseline&&v.advice!==active)history.append(button("采用此版本",()=>confirmAction("采用",v.advice,async()=>{
            await request("/guidance",{enable:true,version:v.version,expected:v.advice});await refresh();
          })));
        }
        box.append(history);
      }
      if(o.candidate)box.append(meta("候选依据 · "+o.candidate.tasks+" 个不同任务中观察到读取、编辑、验证且正常结束。仅表示操作顺序，不能证明修改正确。"));
      if(e.previous)box.append(button("恢复上一条建议",()=>confirmAction("恢复",e.previous,async()=>{
        await request("/guidance",{enable:true,restore:true,expected:e.previous});await refresh();
      })));
      if(active&&e.proposal&&active!==e.proposal)box.append(button("替换为当前建议",()=>confirmAction("替换",e.proposal,async()=>{
        await request("/guidance",{enable:true,expected:e.proposal});await refresh();
      })));
      box.append(meta("模型重试 "+o.retries+" · 部分完成 "+o.partial+" · 已接受文件 "+o.accepted+
        " · 撤销文件 "+o.reverted+" · 自动停用建议 "+o.rollbacks));
      if(o.comparison){
        const {baseline:a,candidate:b,rollback}=o.comparison;
        box.append(meta("最近一次同路由对照 · 各 5 个任务 · 正常结束 "+a.success+" → "+b.success+
          " · 中位 tokens "+a.tokens+" → "+b.tokens+(rollback?" · 建议已回退":"")));
      }
      if(e.proposal)box.append(button("对照测试建议",()=>confirmAction("测试",
        "使用主模型调用两次，只发送四个模拟案例和规则建议。可能产生费用，不执行工具。",async()=>{
          const t=await request("/trial",{confirm:true});
          const report=s=>s.passed+"/"+t.total+" · "+(s.tokens??"未知")+" tokens · "+ms(s.ms);
          box.append(meta(t.model+" · "+t.version+"　默认 "+report(t.baseline)+"　建议 "+report(t.candidate)),
            meta("只反映模拟选择题的表现，真实任务效果需另行验证。"));
        })));
    }
    if (active || e.proposal) box.append(button(active ? "停用本会话建议" : "本会话采用建议", async () => {
      await request("/guidance",{enable:!active,expected:active?null:e.proposal});
      await refresh();
    }));
    if (active && active === e.proposal) {
      box.append(button("保存为工作区技能", () => confirmAction("保存",
        "将当前建议写入 .r-agent/skills，技能仅供手动调用。", async () => {
          const saved = await request("/skill", {});
          box.append(meta("已保存 " + saved.path + "　调用 /skill:" + saved.name));
        })));
    }
  }
  function memories() {
    const stamp = ++generation;
    const input = el("input");
    input.type = "search";
    input.placeholder = "搜索原文、工具或文件路径";
    input.setAttribute("aria-label", input.placeholder);
    const results = el("div");
    let serial = 0;
    async function list(offset = 0) {
      const version = ++serial;
      const rows = await request("/shards?" + new URLSearchParams({
        thread_id:session, query:input.value, offset
      }));
      if (stamp !== generation || version !== serial) return;
      results.replaceChildren();
      for (const item of rows) {
        const output = el("pre");
        output.hidden = true;
        const link = button("查看原文", async () => {
          if (!output.hidden) {
            output.hidden = true;
            link.textContent = "查看原文";
            return;
          }
          const params = new URLSearchParams({thread_id:session, ref:item.ref});
          let pos = 0;
          const more = button("继续读取", async () => {
            params.set("offset", pos);
            const part = await request("/shards?" + params);
            const chars = Array.from(part).slice(0,6000);
            output.append(document.createTextNode(chars.join("")));
            pos += chars.length;
            if (pos >= item.chars || !chars.length) more.remove();
            else output.append(more);
          });
          link.textContent = "收起";
          output.hidden = false;
          output.replaceChildren(more);
          more.click();
        });
        const actions=[link];
        if("shared_topic" in item)actions.push(button(item.shared_topic?"撤销共享 · "+item.shared_topic:"共享到项目",async()=>{
          const topic=item.shared_topic?"":prompt("共享主题（最多 80 字）");
          if(topic===null||(!item.shared_topic&&!topic.trim()))return;
          if(!confirm(item.shared_topic?"确认撤销此分片的共享？":"原始分片可能包含工具输出或私有信息，同项目其他会话将能读取并发送给模型。确认共享？"))return;
          await request("/share",{ref:item.ref,topic,confirm:true});await list(offset);
        }));
        results.append(row(item.kind + " · " + item.mode,...actions),
          meta(item.ref + " · " + (item.summary || item.preview)), output);
      }
      if (!rows.length) results.append(meta("没有找到片段"));
      if (offset) results.append(button("上一页", () => list(offset-16)));
      if (rows.length === 16) results.append(button("下一页", () => list(offset+16)));
    }
    const search = button("搜索", () => list());
    input.onkeydown = e => { if (e.key === "Enter") search.click(); };
    detail.replaceChildren();
    block("会话记忆", input, search).append(results);
    return list();
  }
  async function refresh(selected, previous) {
    const stamp = ++generation;
    notice.hidden = true;
    nav.replaceChildren(button("会话记忆", memories)); detail.replaceChildren(meta("正在读取…"));
    const data = previous || (session ? await request("?"+new URLSearchParams({thread_id:session,brief:true,selected:selected || ""})) : {runs:[]});
    if (previous) {
      const full = await request("/detail?" + new URLSearchParams({thread_id:session,run_id:selected}));
      data.runs = data.runs.map(r => r.id === selected ? full : r);
    }
    if (stamp !== generation) return;
    if(session)nav.append(button("会话分支",async()=>{
      const links=await request("/branches?"+new URLSearchParams({thread_id:session}));
      if(stamp!==generation)return;
      detail.replaceChildren();
      if(!links.length)detail.append(meta("选择一个已完成的回合创建分支。"));
      for(const link of links){
        const parent=link.child===session, target=parent?link.source:link.child;
        const box=block((parent?"来源":"分支")+" · "+target.slice(0,12),button("切换",async()=>{
          panel.close();await openThread(target);
        }));
        box.append(meta((link.isolated?"独立工作树":"共享文件")+" · 来源回合 "+link.run));
      }
    }));
    $("runCount").textContent = data.runs.length + " 轮";
    detail.replaceChildren();
    if (!data.runs.length) {
      detail.append(el("p","emptyRun","发送一条消息后，可以在这里查看耗时、模型用量和文件变更。历史版本的会话从下一轮开始记录。"));
      return;
    }
    const run = data.runs.find(r => r.id === selected) || data.runs[0];
    for (const r of data.runs) {
      const b = button(new Date(r.at).toLocaleString("zh-CN",{hour12:false}), () => refresh(r.id,data),"");
      b.append(el("span","meta",labels[r.status] + " · " + ms(r.duration_ms)));
      b.setAttribute("aria-current", String(run === r));
      nav.append(b);
    }
    const u = run.usage;
    const header = row(labels[run.status], el("span","duration",ms(run.duration_ms)));
    detail.append(header, meta("模型 " + run.model_calls + " 次　首次正文 " + (run.first_text_ms == null ? "—" : ms(run.first_text_ms)) +
       "　重复工具 " + run.repeats + " 次"), meta("输入 " + (u.input_tokens || 0) + "　输出 " + (u.output_tokens || 0) +
       "　缓存 " + percent(u.cached_tokens,u.input_tokens) + (run.estimated_cost == null ? "" : "　估算费用 " + run.estimated_cost)));
    const view = run.context_usage?.at(-1);
    if (run.routing) detail.append(meta("路由 " + run.routing + " · " + (view?.model || "—") +
      " · 窗口 " + (view?.window || "—") + (run.task_cost == null ? "" : " · 任务估算费用 " + run.task_cost)));
    if (view) {
      const e = view.estimated;
      detail.append(meta(`最近请求 · 工具 ${view.selected}/${view.available} · 实报输入 ${view.reported_input ?? "—"}`),
        meta(`${view.encoding || "估算"} tokens · 系统 ${e.system} · 工具定义 ${e.tools} · 消息 ${e.messages} · 工具结果 ${e.results} · 摘要 ${e.summary}`));
    }
    if (run.task_calls != null) detail.append(meta("任务累计 " + run.task_calls + " 次模型调用 · " + run.task_tokens + " tokens"));
    if (run.checkpoints != null) detail.append(meta("检查点 " + run.checkpoints + " 个　" +
       (run.checkpoint_bytes/1024).toFixed(1) + " KiB　图版本 " + run.graph.slice(0,12)));
    for(const option of run.context_usage?.at(-1)?.routes||[])detail.append(meta(option.route+" · 评分 "+option.score+" · 历史任务 "+option.samples+" · 延迟中位 "+(option.latency_ms??"—")+" ms · 预计本次费用 "+(option.estimated_cost??"未知")));
    for(const s of run.work_plan?.steps||[]) detail.append(meta(s.id+" · "+s.state+" · "+s.goal+" · 验收 "+s.accept+(s.evidence?" · "+s.evidence:"")));
    if (run.guidance_disabled) detail.append(meta("连续三次失败或达到限制，本会话的建议已自动停用。"));
    if (run.reason) detail.append(el("p","",run.reason));
    timeline(run);
    if (run.status === "done" && run.checkpoint) {
      const branch = async worktree => {
        const next = await request("/branch",{run_id:run.id, worktree});
        panel.close(); await loadThreads(); await openThread(next.thread_id);
      };
      const preview=el("div");
      const show=async offset=>{
        const snapshot=await request("/replay?"+new URLSearchParams({thread_id:session,run_id:run.id,offset}));
        if(generation!==stamp)return;
        preview.replaceChildren(meta("检查点共 "+snapshot.count+" 条消息 · 每条展示前 2500 字 · 不执行工具"));
        if(snapshot.older!=null)preview.append(button("更早",()=>show(snapshot.older)));
        if(offset)preview.append(button("较新",()=>show(offset-20)));
        for(const message of snapshot.messages)preview.append(meta(message.role),el("pre","",message.content));
        if(snapshot.plan?.steps?.length)preview.append(el("pre","",JSON.stringify(snapshot.plan,null,2)));
      };
      block("从本轮继续",...(data.replay?[button("回放对话",()=>show(0))]:[]), button("新建会话分支", () => branch(false)),
        button("在独立工作树中继续", () => confirmAction("创建", "将从 Git HEAD 在同级目录新建独立工作树，不复制未提交更改。", () => branch(true))));
      detail.append(preview);
    }
    await files(run, stamp);
    if (generation === stamp) evaluation(data);
    detail.scrollTop = 0;
  }
  $("runsBtn").onclick = () => {
    session = threadId;
    panel.showModal();
    refresh().catch(showError);
  };
  $("runStorage").onclick = async () => {
    const stamp = ++generation;
    if (!session) return;
    notice.hidden = true;
    const query = "?" + new URLSearchParams({thread_id:session});
    try {
      const u = await request("/storage" + query);
      if (stamp !== generation) return;
      const bytes = x => x < 1048576 ? (x/1024).toFixed(1)+" KiB" : (x/1048576).toFixed(2)+" MiB";
      detail.replaceChildren();
      nav.querySelectorAll("button").forEach(b => b.setAttribute("aria-current", "false"));
      const box = block("本会话的文件快照", meta(u.files+" 份 · "+u.decided+" 份已处理"));
      const bar = el("progress","storageBar");
      bar.max = Math.max(1,u.limit || u.raw,u.stored);
      bar.value = u.stored;
      bar.setAttribute("aria-label","快照存储占用");
      box.append(meta("已存 "+bytes(u.stored)+"　原文 "+bytes(u.raw)+"　上限 "+(u.limit?bytes(u.limit):"未设置")),bar);
      box.append(meta("归档包含修改前后的完整文件，可能含敏感内容。清理只移除未固定且已处理的快照。未处理或固定的快照可能超过容量上限。"));
      if (u.files) box.append(button("下载 ZIP",()=>{ location.href="/chat/runs/archive"+query; }));
      if (u.decided) box.append(button("清理已处理快照",()=>confirmAction("清理","将永久删除这些快照，工作区文件保留。",async()=>{
        const result = await fetch("/chat/runs/storage"+query,{method:"DELETE"});
        if(!result.ok) throw Error("清理失败");
        await refresh();
      }),"action warn"));
    } catch(error) { showError(error); }
  };
  $("runRefresh").onclick = () => refresh().catch(showError);
  $("runClose").onclick = () => panel.close();
  panel.onclose = () => ++generation;
})();

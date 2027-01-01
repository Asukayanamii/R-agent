(() => {
  const {row,button,input}=window.taskPanel;
  window.addLabPanel("memory_map","记忆图谱",form=>{
    form.append(el("small","","按主题连接项目记忆与共享引用。点击节点查看来源，更正后需在项目记忆里重新启用。"));
  },({nodes,total},send)=>{
    const card=el("article"), detail=el("div"), search=input("搜索主题、内容或来源","search");
    const select=el("select"), topics=[...new Set(nodes.map(n=>n.topic))];
    select.setAttribute("aria-label","主题");
    for(const topic of topics)select.append(new Option(topic,topic));
    const viewport=el("div","sheetScroll");
    const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("width","100%");svg.style.minWidth="540px";
    svg.setAttribute("aria-label","主题、记忆和来源");
    viewport.append(svg);
    function shape(type,attrs,text){
      const element=document.createElementNS(svg.namespaceURI,type);
      for(const [k,v] of Object.entries(attrs))element.setAttribute(k,v);
      element.textContent=text??"";svg.append(element);return element;
    }
    function focus(node){
      detail.replaceChildren(el("p","",node.label),el("small","","来源 · "+(node.source||"项目记忆")+" · "+
        (node.shared?(node.conflict?"同主题存在多份证据":"共享引用"):node.stale?"来源变化":node.active?"已启用":"已停用")));
      if(!node.shared)detail.append(button("更正并停用",()=>{
        const value=prompt("更正记忆内容",node.label);
        if(value&&value!==node.label)return send("correct",{id:node.id,value,original:node.label});
      }));
    }
    function draw(){
      svg.replaceChildren();detail.replaceChildren();
      const term=search.value.trim().toLowerCase();
      const rows=nodes.filter(n=>term?[n.label,n.source,n.topic].join(" ").toLowerCase().includes(term):n.topic===select.value);
      if(!rows.length){detail.append(el("p","","未找到匹配的记忆"));viewport.hidden=true;return;}
      viewport.hidden=false;
      const height=rows.length*42+22,mid=height/2;
      svg.setAttribute("viewBox","0 0 660 "+height);
      shape("text",{x:4,y:mid,fill:"currentColor","font-size":13},term?"搜索结果":select.value.slice(0,9));
      rows.forEach((node,i)=>{
        const y=i*42+32;
        shape("path",{d:"M128 "+mid+" C173 "+mid+" 148 "+y+" 194 "+y+" H460",fill:"none",stroke:"var(--border)","stroke-width":2});
        shape("circle",{cx:194,cy:y,r:5,fill:node.stale||node.conflict?"#c47332":"var(--link)"});
        const label=shape("text",{x:208,y:y-6,fill:"currentColor",role:"button",tabindex:0,"font-size":13},node.label.slice(0,17));
        label.style.cursor="pointer";label.onclick=()=>focus(node);
        label.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();focus(node);}};
        shape("text",{x:470,y:y+4,fill:"var(--text-dim)","font-size":12},(node.source||"手动记录").slice(0,20));
      });
      focus(rows[0]);
    }
    search.oninput=draw;select.onchange=()=>{search.value="";draw();};
    card.append(row(select,search),el("small","","显示最近 "+Math.min(total,60)+" / "+total+" 条项目记忆及至多 8 条共享引用"),viewport,detail);
    draw();return card;
  });
})();

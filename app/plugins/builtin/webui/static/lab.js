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
    panels.set(name,{label,compose:()=>compose(form,send),draw:item=>draw(item,send)});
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
    draw:item=>panels.get(selected).draw(item)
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

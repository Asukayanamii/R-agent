(() => {
  const {register,api,workspace,editor,area,row,button,refresh}=window.taskPanel;
  const views=new Map();
  function render(item){
    const card=el("article"), spec=item.spec;
    const request=(action,value="")=>api("/studio",{workspace:workspace(),key:item.id,action,value,confirm:true});
    card.append(row(el("strong","",spec.title),el("small","",item.kind+" · "+spec.name+" · "+(item.active?"已安装":"未安装"))));
    const details=el("details");
    details.append(el("summary","","查看版本 "+item.id.slice(0,8)),el("pre","",JSON.stringify(spec,null,2)));
    card.append(details);
    if(item.kind==="tool"){
      const input=area("试用文本",8192), output=el("pre");
      input.value=spec.examples[0].source;
      card.append(input,button("试运行",async()=>{output.textContent=await request("trial",input.value);}),output);
    }
    views.get(item.kind)?.(card,item,request);
    function change(label,verb){
      return button(label,async()=>{
        if(confirm(label+"？仅作用于当前项目。\n"+JSON.stringify(spec,null,2))){
          await request(verb);
          await refresh();
        }
      });
    }
    card.append(row(item.active?change("停用","disable"):change(item.kind==="app"?"固定到项目":"安装","install"),change("删除","remove")));
    return card;
  }
  window.creationViews=views;
  register("studio","创作室",{draw:render,compose(){
    editor.append(el("small","","编辑后先保存副本，再固定到项目。已经固定的版本可停用或删除。"));
  }});
})();

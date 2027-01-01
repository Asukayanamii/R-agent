(() => {
  const {row,button,show}=window.taskPanel;
  let selected,preview,drawPack;
  const bundle=items=>JSON.stringify({api:"capability:v1",items});
  function download(pack){
    const a=el("a");
    a.href=URL.createObjectURL(new Blob([JSON.stringify(pack)],{type:"application/json"}));
    a.download="r-agent-pack.json";a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  }
  window.addLabPanel("packs","能力包",(form,send)=>{
    selected=new Set();
    preview=el("div");
    const file=el("input");file.type="file";file.accept=".json";
    drawPack=async(data,exporting)=>{
      preview.replaceChildren();
      const pack=await send("preview",{data});
      for(const entry of pack.items){
        const section=el("details");section.open=true;
        section.append(el("summary","",entry.kind+" · "+(entry.spec.name||entry.spec.steps.join(" → "))),
          el("pre","",JSON.stringify(entry.spec,null,2)));
        if(!exporting)section.append(button("导入为未启用副本",async()=>{
          if(!confirm("确认已核对内容？工作流仅保存模板，不会启动。"))return;
          await send("import",{data:bundle([entry])});
          section.replaceChildren(el("p","","已导入，请在对应面板核对。"));
        }));
        preview.append(section);
      }
      if(exporting)preview.append(button("下载已预览的能力包",()=>{
        if(confirm("表格数据、任务说明和工具样例会随文件分享。确认没有个人信息或凭据？"))download(pack);
      }));
    };
    form.append(el("small","","勾选下方能力预览导出，或选择本地文件预览后逐项导入。不会携带安装状态。"),
      row(file,button("预览导入",async()=>{
        const f=file.files[0];if(!f||f.size>256000)throw Error("请选择不超过 256 KB 的 JSON 文件");
        await drawPack(await f.text(),false);
      }),button("预览导出",()=>{
        if(!selected.size)throw Error("请先勾选能力");
        return drawPack(bundle([...selected].map(x=>JSON.parse(x))),true);
      })),preview);
  },(item,send)=>{
    const entry={kind:item.kind,spec:item.spec};
    const card=el("article"),label=el("label"),key=JSON.stringify(entry),box=el("input");
    box.type="checkbox";box.checked=selected.has(key);
    box.onchange=()=>box.checked?selected.add(key):selected.delete(key);
    label.append(box," "+entry.kind+" · "+(entry.spec.name||entry.spec.steps.join(" → ")));
    card.append(label);
    if(item.kind==="recipe"){
      card.append(button("在任务模板中打开",async()=>{
        await show("recipes");
        document.querySelector("#taskComposer textarea").value=JSON.stringify(entry.spec,null,2);
      }));
      if(item.local)card.append(button("移除模板",()=>{if(confirm("移除导入的模板？"))return send("remove",{id:item.local});}));
    }
    return card;
  });
})();

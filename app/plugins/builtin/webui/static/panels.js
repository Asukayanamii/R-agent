(() => {
  const {input,button,row}=window.taskPanel;
  const totals={sum:"合计",mean:"均值",max:"最大值"};
  function mount(parent,spec) {
    const m=spec.metric, sheet=el("section","dataSheet"), filter=input("筛选表格","search");
    const output=el("output"), scroll=el("div","sheetScroll"), table=el("table");
    const heading=table.createTHead().insertRow(), body=table.createTBody();
    const data=spec.rows.map(r=>r.slice());
    let order=-1, direction=1;
    const cells=data.map((values,i)=>{
      const line=body.insertRow();
      const nodes=values.map((value,j)=>{
        const cell=line.insertCell();
        if(spec.editable){
          const field=input(spec.columns[j]+" · "+(i+1),typeof value==="number"?"number":"text");
          field.maxLength=300;
          field.step="any";
          field.value=value;
          field.onchange=()=>{
            const next=field.type==="number"?field.valueAsNumber:field.value;
            if(typeof next==="string" || Math.abs(next)<=1e12)values[j]=next;
            field.value=values[j]; update();
          };
          cell.append(field);
        }else cell.textContent=value;
        return cell;
      });
      const bar=el("div","sheetBar");
      nodes[m].append(bar);
      return {values,line,bar};
    });
    function update(){
      const visible=cells.filter(c=>c.values.join(" ").toLowerCase().includes(filter.value.toLowerCase()));
      const values=visible.map(c=>c.values[m]), scale=Math.max(...values.map(Math.abs))||1;
      const sum=values.reduce((a,b)=>a+b,0);
      const total=spec.summary==="max"?Math.max(...values):spec.summary==="mean"?sum/values.length:sum;
      output.textContent=visible.length?spec.columns[m]+" · "+totals[spec.summary]+"  "+total.toLocaleString(undefined,{maximumFractionDigits:6})+"  /  "+values.length+" 行":"没有匹配项，请更换筛选词";
      if(order>=0)visible.sort((a,b)=>{
        const x=a.values[order],y=b.values[order];
        return direction*(typeof x==="number"&&typeof y==="number"?x-y:String(x).localeCompare(String(y),undefined,{numeric:true}));
      });
      for(const {values,bar} of visible){
        bar.style.width=100*Math.abs(values[m])/scale+"%";
        bar.classList.toggle("negative",values[m]<0);
      }
      body.replaceChildren(...visible.map(c=>c.line));
    }
    spec.columns.forEach((name,j)=>{
      const th=el("th");
      th.append(button(name,()=>{
        direction=order===j?-direction:1;order=j;
        for(const cell of heading.cells)cell.removeAttribute("aria-sort");
        th.setAttribute("aria-sort",direction>0?"ascending":"descending");update();
      }));
      heading.append(th);
    });
    filter.oninput=update;
    scroll.append(table);sheet.append(row(filter,output),scroll);parent.append(sheet);update();
    return ()=>({...spec,rows:data.map(r=>r.slice())});
  }
  window.creationViews.set("app",(card,item)=>mount(card,item.spec));
  window.mountSheet=mount;
})();

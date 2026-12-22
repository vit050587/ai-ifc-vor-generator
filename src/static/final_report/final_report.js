(() => {
  let reportLocks=0, previousOverflow;
  const esc=value=>String(value??'').replace(/ВОР (?:заказчика|застройщика)/gi, 'ВОР проекта').replace(/заказчика|застройщика/gi, 'проекта').replace(/заказчик|застройщик/gi, 'проект').replace(/[&<>"']/g, char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const reportUrl=new URL('report.html',document.currentScript.src);
  window.openFinalReport=async (sid, API_BASE,mount)=>{
    if(!sid)return;
    const button=document.getElementById('finalReportBtn');
    if(button)button.disabled=true;
    let message=document.getElementById('typVorMsg') || document.getElementById('finalReportMessage');
    if(!message){message=document.createElement('span');message.id='finalReportMessage';message.setAttribute('role','status');if(button)button.after(message);}
    message.textContent='Загрузка итогового отчёта…';
    try{
      const response=await fetch(`${API_BASE}/session/${sid}/final-report`),data=await response.json();
      if(button && !button.isConnected)return;
      if(!response.ok)throw new Error(data.detail||'Не удалось открыть итоговый отчёт');
      message.textContent='';(mount||createReportHost(sid,API_BASE))('vor',{type:'final-report-data',data});
      return data.rebuilt;
    }catch(error){message.textContent=error.message;}
    finally{if(button)button.disabled=false;}
  };
  const estimateReportUrl=new URL('estimate_report.html',document.currentScript.src);
  window.openEstimateReport=async (sid, API_BASE,mount)=>{
    if(!sid)return;
    try{
      const response=await fetch(`${API_BASE}/session/${encodeURIComponent(sid)}/estimate/compare`),report=await response.json();
      if(!response.ok||report.status!=='ready')throw new Error(report.detail||'Не удалось открыть сравнение смет');
      (mount||createReportHost(sid,API_BASE))('estimate',{type:'estimate-report-data',report});
    }catch(error){alert(error.message);}
  };
  function typicalQuantityState(row, tolerances){
    if(incompleteVolume(row))return 'different';
    const g=row.generatedQuantity,c=row.customerQuantity;
    if((g==null||g===0)&&(c==null||c===0))return 'empty';
    if(row.sectionUnassigned)return 'unassigned';
    if(g==null)return 'customer';
    if(c==null)return 'expert';
    const name=(row.work||row.generatedWork||row.customerWork||'').toLowerCase();
    const family=/шт/i.test(row.unit||'')?'pieces':/арматур|стержн|каркас/.test(name)?'rebar':/опалуб/.test(name)?'formwork':/бетон/.test(name)?'concrete':'other';
    const difference=Math.abs(g-c);
    if(g===c)return 'matched';
    return c!==0&&difference/Math.abs(c)*100<=tolerances[family]+1e-10?'tolerance':'different';
  }
  function volumeNote(row, side){
    const source=row[side+'VolumeSource']||(side==='generated'?row.modelReason:row.customerReason);
    const calculation=row[side+'Calculation'];
    return [source,calculation?'Расчёт: '+calculation:'',side==='generated'&&row.inlineResource?volumeNote(row.inlineResource,side):''].filter(Boolean).join('\n');
  }
  function typicalRowState(row, tolerances){
    if(row.rebarTotalMismatch)return 'different';
    const state=typicalQuantityState(row,tolerances);
    if(['matched','tolerance'].includes(state)){
      if(row.resourceDifference||row.sectionResourceDifference||row.concreteDifference)return 'resources';
      if(['mismatch','missing_data'].includes(row.parameterComparison?.status)||row.status==='group_composition_difference'||row.pileMarkDifference)return 'different';
    }
    if(state==='matched'&&row.sectionPartial)return 'tolerance';
    if(state==='matched'&&row.copiedFromVor)return 'copied';
    return state;
  }
  function incompleteVolume(row){
    return row.architectureComparison&&['ifc_quantity_incomplete','project_quantity_incomplete'].includes(row.status);
  }
  function typicalDeviationReason(row,tolerances){
    if(incompleteVolume(row))return 'Исходный объём неполон. Разность не рассчитана.';
    const state=typicalQuantityState(row,tolerances),reasons=row.pileMarkDifference?[row.pileMarkDifference]:[];
    const warning=(row.customerVolumeSource||'').match(/Проверьте (?:поз\.|сумму ресурсов)[^\n]*/);
    if(warning)return warning[0];
    if(row.parentRebarCheck&&state==='customer')return '—';
    if((row.generatedVolumeSource||row.customerVolumeSource||'').includes('Работа не является типовой'))return 'Работа не является типовой';
    if(state==='unassigned')return 'Секция не определена; объёмы не сравниваются';
    if(row.sectionPartial)reasons.push('Часть элементов группы не распределена по секциям; расчётный объём неполный');
    if(row.sectionCounterpartUnassigned)reasons.push('На другой стороне есть объёмы без указания секции');
    if(state==='empty')reasons.push('Нет данных об объёмах');
    else if(state==='customer')reasons.push('Не найдено в IFC модели');
    else if(state==='expert')reasons.push('Не найдено в ВОР застройщика, есть в IFC модели');
    else if(state==='different')reasons.push('Объём за пределами допуска');
    const resource=row.inlineResource||row;
    if((resource.work||resource.generatedWork||'').toLowerCase().includes('марка в ifc не указана')){
      const source=resource.generatedVolumeSource||resource.modelReason||'';
      const marker=['Возможная марка бетона по проектным документам','Марка бетона для этой конструкции не найдена','Марка бетона не установлена'].find(phrase=>source.includes(phrase));
      reasons.push(marker?source.slice(source.indexOf(marker)):'Проверка марки бетона по ПОС, ПД и ПЗ не подтверждена; сформируйте ВОР повторно');
    }
    if(row.status==='group_composition_difference')reasons.push(row.groupDifference||'Различается состав группы');
    if(row.concreteDifference)reasons.push(row.concreteDifference);
    if(row.sectionResourceDifference||(row.resourceDifference&&!row.concreteDifference))reasons.push('Различается состав или параметры ресурсов');
    const parameters=row.parameterComparison||{};
    if(['mismatch','missing_data'].includes(parameters.status)){
      const details=(parameters.differences||[]).map(item=>`${item.label}: в проекте — ${item.customer||'не указано'}, в расчёте — ${item.generated||'не указано'}`);
      details.push(...(parameters.missingCustomer||[]).map(label=>`${label}: в проекте — не указано`));
      details.push(...(parameters.missingGenerated||[]).map(label=>`${label}: в расчёте — не указано`));
      reasons.push(details.length?'Сметные параметры: '+details.join('; '):'Сметные параметры не совпадают или не заполнены');
    }
    if((row.status==='group_composition_difference'||row.concreteDifference||['mismatch','missing_data'].includes(parameters.status))&&['matched','tolerance'].includes(state))reasons.unshift(state==='matched'?'Объём совпадает':'Объём в допуске');
    return reasons.join('; ')||'—';
  }
  function typicalReview(row,reviews,tolerances){
    return reviews[row.reviewId]||(['matched','copied'].includes(typicalRowState(row,tolerances))?{reason:'none',decision:'passed'}:{});
  }
  function createReportHost(sid,API_BASE){
    const opener=document.activeElement,dialog=document.createElement('dialog');
    dialog.className='vor-report-host';
    dialog.setAttribute('aria-label','Сравнительный анализ');
    const frames={},tabs={};
    const labels={vor:'Сравнительный анализ ВОР',estimate:'Сравнительный анализ Сметы'};
    const buttons={vor:'finalReportBtn',estimate:'estimateReportBtn'};
    const current=()=>typeof currentSessionId!=='undefined'&&sid===currentSessionId;
    let active,busy=false;
    const nav=document.createElement('nav'),list=document.createElement('div'),status=document.createElement('span');
    nav.id='reportNavigation';
    list.setAttribute('role','tablist');
    list.setAttribute('aria-label','Сравнительные анализы');
    status.setAttribute('role','status');
    function select(kind){
      active=kind;
      for(const [key,frame] of Object.entries(frames))frame.hidden=key!==kind;
      for(const [key,tab] of Object.entries(tabs)){
        tab.setAttribute('aria-selected',String(key===kind));
        tab.tabIndex=key===kind?0:-1;
      }
    }
    async function switchTab(kind){
      if(busy||!current()||kind===active)return;
      busy=true;
      try{
        const report=frames[active].contentWindow;
        if(active==='estimate'&&report.canLeaveEstimate&&!await report.canLeaveEstimate())return;
        if(active==='vor'&&report.document.getElementById('saveReview')?.disabled)return;
        if(!dialog.open)return;
        status.textContent='';
        if(frames[kind])select(kind);
        else{
          status.textContent='Загрузка…';
          const source=document.getElementById(buttons[kind]);
          await source.loadReport(mount);
          const message=document.getElementById(kind==='vor'?'typVorMsg':'estimateMsg');
          status.textContent=frames[kind]?'':message?.textContent||'Не удалось открыть отчёт';
        }
      }finally{
        busy=false;
        if(dialog.open)tabs[active].focus();
      }
    }
    if(current()){
      for(const [kind,id] of Object.entries(buttons)){
        const source=document.getElementById(id);
        if(!source||source.hidden)continue;
        const tab=tabs[kind]=document.createElement('button');
        tab.type='button';
        tab.textContent=labels[kind];
        tab.setAttribute('role','tab');
        tab.setAttribute('aria-controls','report-'+kind);
        tab.onclick=()=>switchTab(kind);
        tab.onkeydown=event=>{
          if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
          event.preventDefault();
          const keys=Object.keys(tabs);
          switchTab(event.key==='Home'?keys[0]:event.key==='End'?keys.at(-1):keys.find(key=>key!==kind)||kind);
        };
        list.appendChild(tab);
      }
      if(Object.keys(tabs).length===2)nav.appendChild(list);
      nav.appendChild(status);
      const downloads=document.createElement('div');
      nav.appendChild(downloads);
      nav.refresh=()=>{
        downloads.replaceChildren();
        if(!current())return;
        for(const id of ['downloadVor','downloadEstimate']){
          const source=document.getElementById(id);
          if(!source||source.hidden)continue;
          const link=source.cloneNode(true);
          link.removeAttribute('id');
          downloads.appendChild(link);
        }
      };
      nav.refresh();
      dialog.appendChild(nav);
    }
    function mount(kind,payload){
      if(!dialog.open)return;
      const frame=frames[kind]=document.createElement('iframe');
      frame.id='report-'+kind;
      frame.title=labels[kind];
      frame.setAttribute('role','tabpanel');
      frame.src=(kind==='vor'?reportUrl:estimateReportUrl).href;
      frame.onload=()=>frame.contentWindow.postMessage({...payload,sid,API_BASE},location.origin);
      dialog.appendChild(frame);
      select(kind);
    }
    const receive=event=>{
      if(event.origin!==location.origin||!dialog.open)return;
      const type=event.data?.type;
      if(event.source===frames[active]?.contentWindow&&type===(active==='vor'?'close-final-report':'close-estimate-report'))dialog.close();
      if(type==='download-final-report'&&event.source===frames.vor?.contentWindow&&event.data.blob instanceof Blob){
        const url=URL.createObjectURL(event.data.blob),link=document.createElement('a');
        link.href=url;link.download='Итоговый_отчёт.xlsx';document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
      }
    };
    window.addEventListener('message',receive);
    dialog.addEventListener('cancel',event=>event.preventDefault());
    dialog.addEventListener('close',()=>{
      window.removeEventListener('message',receive);
      dialog.remove();
      if(--reportLocks===0){document.body.style.overflow=previousOverflow[0];document.documentElement.style.overflow=previousOverflow[1];}
      if(opener?.isConnected)opener.focus();
    },{once:true});
    if(reportLocks++===0){previousOverflow=[document.body.style.overflow,document.documentElement.style.overflow];document.body.style.overflow='hidden';document.documentElement.style.overflow='hidden';}
    document.body.appendChild(dialog);
    dialog.showModal();
    return mount;
  }

  function mountReport(data,sid,API_BASE){
    const hasVolume=row=>[row.generatedQuantity,row.customerQuantity].some(value=>value!=null&&value!==0);
    const reportRows=rows=>{const parents=new Set(rows.filter(hasVolume).map(row=>row.parentReviewId).filter(Boolean));return rows.filter(row=>hasVolume(row)||((parents.has(row.reviewId)||hasVolume(row.inlineResource||{}))&&row.generatedQuantity==null&&row.customerQuantity==null));};
    data={...data,comparisonRows:reportRows(data.comparisonRows||[]),sectionRows:reportRows(data.sectionRows||[])};
    let rows=data.comparisonRows||[];const reviews=data.expertReviews||{};
    const reasons=data.reviewReasons||{},decisions=data.reviewDecisions||{};
    const tolerances={...(data.summary?.tolerances||{concrete:3,formwork:3,rebar:3,pieces:0,other:3})};
    const labels={matched:'Совпало',copied:'Совпало, скопировано из ВОР проекта',tolerance:'В допуске',different:'Отклонение',resources:'Отличие ресурсов',expert:'Только в расчёте',customer:'Только в ВОР проекта',empty:'Нет данных',unassigned:'Без разбивки'};
    const classes={matched:'s-m',copied:'s-m',tolerance:'s-t',different:'s-b',resources:'s-t',expert:'s-o',customer:'s-o',empty:'s-u',unassigned:'s-u'};
    const filterState=row=>{const state=typicalRowState(row,tolerances);return state==='copied'?'matched':state;};
    const colors={matched:'ok',tolerance:'tol',different:'bad',resources:'tol',expert:'only',customer:'only',empty:'unit',unassigned:'unit'};
    const number=v=>v==null?'—':Number(v).toLocaleString('ru-RU',{maximumFractionDigits:5});
    const byId=id=>document.getElementById(id);
    const tbody=byId('tb'),kpis=byId('kpis'),aside=byId('aside'),card=byId('card'),tip=byId('tip');
    const scrollArea=document.querySelector('.wrap');
    let selectedStatus='',selected=null,visibleRowIds=[];
    const message=byId('message'),hint=data.summary?.explanation||message.textContent;message.textContent=hint;
    const mode=byId('reportMode'),sectionFilter=byId('sectionFilter');
    const sectionNames=[...new Set((data.sectionRows||[]).filter(row=>!row.sectionUnassigned).map(row=>row.sections).filter(Boolean))];
    const unassigned=(data.sectionRows||[]).find(row=>row.sectionUnassigned);
    sectionFilter.innerHTML='<option value="">Все</option>'+sectionNames.map(name=>`<option value="${esc(name)}">${esc(name)}</option>`).join('')+(unassigned?`<option value="__unassigned__">${esc(unassigned.sections||'Все секции')} — без разбивки</option>`:'');
    mode.onchange=()=>{
      if(mode.value==='sections'&&!(data.sectionLabels||[]).length){
        mode.value='summary';message.textContent=data.sectionDataAvailable?'Секции не обнаружены в проекте.':'Данные по секциям ещё не сформированы. Сформируйте ВОР повторно.';return;
      }
      rows=mode.value==='sections'?data.sectionRows:data.comparisonRows;
      byId('sectionFilterLabel').hidden=mode.value!=='sections';sectionFilter.value='';selected=null;aside.style.display='none';selectedStatus='';message.textContent=hint;render();
    };
    sectionFilter.onchange=()=>{selected=null;aside.style.display='none';render();};
    const options=(items,value)=>'<option value="">Выберите из списка</option>'+Object.entries(items).map(([key,label])=>`<option value="${esc(key)}" ${key===value?'selected':''}>${esc(label)}</option>`).join('');
    const closeCard=()=>{aside.style.display='none';selected=null;render();};
    const close=()=>parent.postMessage({type:'close-final-report'},location.origin);
    document.querySelector('[data-close]').onclick=close;
    document.querySelector('[data-close-card]').onclick=closeCard;
    document.addEventListener('keydown',event=>{if(event.key==='Escape'){event.preventDefault();if(selected!==null)closeCard();else close();}});
    byId('tol').innerHTML=[['concrete','Бетон'],['formwork','Опалубка'],['rebar','Арматура'],['pieces','Штучные'],['other','Прочее']].map(([key,label])=>`<label>${label}<input type="number" data-t="${key}" min="0" max="100" step="0.1" value="${tolerances[key]}" aria-label="Допуск: ${label}, %"> %</label>`).join('');
    byId('tol').oninput=event=>{const input=event.target;if(input.dataset.t&&input.value!==''&&input.checkValidity()){tolerances[input.dataset.t]=Number(input.value);render();}};
    byId('q').oninput=byId('onlyBad').onchange=()=>render();
    kpis.onclick=event=>{
      const button=event.target.closest('[data-status]');if(!button)return;
      const status=button.dataset.status;selectedStatus=selectedStatus===status?'':status;
      if(['matched','tolerance','empty','unassigned'].includes(selectedStatus))byId('onlyBad').checked=false;
      render();kpis.querySelector(`[data-status="${status}"]`).focus();
    };
    const showEmpty=byId('showEmpty');
    byId('emptySectionsLabel').hidden=!data.templateOutline?.length;
    showEmpty.onchange=()=>{
      if(!showEmpty.checked&&selectedStatus==='empty')selectedStatus='';
      render();
    };
    scrollArea.onscroll=()=>{tip.style.display='none';};
    const mark=()=>document.querySelectorAll('#tb td .cl').forEach(d=>d.parentElement.classList.toggle('more',d.scrollHeight>d.clientHeight+1));
    addEventListener('resize',()=>{mark();});
    function render(){
      const base=mode.value==='sections'?data.sectionRows:data.comparisonRows;
      rows=showEmpty.checked?base.concat(data.emptyWorks||[]):base;
      const counts=Object.fromEntries(Object.keys(colors).map(key=>[key,0]));rows.forEach(row=>counts[filterState(row)]++);
      kpis.innerHTML=`<button type="button" class="kpi total ${selectedStatus===''?'on':''}" data-status="" aria-pressed="${selectedStatus===''}" style="border-left-color:var(--navy)"><b>${rows.length}</b><span>Всего позиций · с данными: ${rows.length-counts.empty}</span></button>`+Object.keys(colors).map(key=>`<button type="button" class="kpi ${selectedStatus===key?'on':''}" data-status="${key}" aria-pressed="${selectedStatus===key}" style="border-left-color:var(--${colors[key]})"><b>${counts[key]}</b><span>${labels[key]}</span></button>`).join('');
      const query=byId('q').value.toLocaleLowerCase('ru'),onlyBad=byId('onlyBad').checked;
      let html='',scope=['','','',''];visibleRowIds=[];
      const visible=new Set(rows.filter(row=>{
        const state=filterState(row);
        return (row.templateOnly||!sectionFilter.value||mode.value!=='sections'||(sectionFilter.value==='__unassigned__'?row.sectionUnassigned:!row.sectionUnassigned&&row.sections===sectionFilter.value))&&(!selectedStatus||state===selectedStatus)&&!(onlyBad&&['empty','matched','tolerance','unassigned'].includes(state))&&
          (!query||['work','generatedWork','customerWork','elementGroup','displayGroup','section','subsection','part','code'].map(k=>row[k]||'').join(' ').toLocaleLowerCase('ru').includes(query));
      }).map(row=>row.reviewId));
      if(['different','resources','expert','customer'].includes(selectedStatus)||onlyBad){
        const families=new Set(rows.filter(row=>visible.has(row.reviewId)).map(row=>row.parentReviewId||row.reviewId));
        rows.forEach(row=>{
          const inSection=!sectionFilter.value||mode.value!=='sections'||(sectionFilter.value==='__unassigned__'?row.sectionUnassigned:!row.sectionUnassigned&&row.sections===sectionFilter.value);
          if(inSection&&families.has(row.parentReviewId||row.reviewId))visible.add(row.reviewId);
        });
      }
      const grouped=new Map();
      if(showEmpty.checked)for(const path of data.templateOutline||[])grouped.set(JSON.stringify(path),[]);
      rows.forEach((row,index)=>{
        if(!visible.has(row.reviewId))return;
        const key=JSON.stringify([row.part||'',row.section||'',row.subsection||'']);
        if(!grouped.has(key))grouped.set(key,[]);
        grouped.get(key).push(index);
      });
      const heading=hierarchy=>{
        const changed=hierarchy.findIndex((value,level)=>value!==scope[level]);
        if(changed>=0)hierarchy.forEach((value,level)=>{if(level>=changed&&value&&!(level===1&&value===scope[1]&&hierarchy[0].includes(' / ')))html+=`<tr class="sec level-${level}"><td colspan="14">${esc(value)}</td></tr>`;});
        scope=hierarchy;
      };
      grouped.forEach((indices,key)=>{
        if(!indices.length&&(query||onlyBad||selectedStatus))return;
        if(!indices.length)heading([...JSON.parse(key),'']);
        indices.forEach(index=>{
        const row=rows[index];
        const state=typicalRowState(row,tolerances),review=typicalReview(row,reviews,tolerances);
        visibleRowIds.push(row.reviewId);
        heading([row.part||'',row.section||'',row.subsection||'',row.displayGroup??row.elementGroup??'']);
        if(row.templateOnly){
          html+=`<tr><td></td><td class="c">${esc(row.code)}</td><td>${esc(row.work)}</td>${'<td class="c">—</td>'.repeat(6)}<td class="c"><span class="pill s-u">${labels.empty}</span></td><td colspan="4"></td></tr>`;
          return;
        }
        const g=row.generatedQuantity,c=row.customerQuantity,delta=g==null||c==null||row.sectionUnassigned||incompleteVolume(row)?null:g-c,percent=delta==null||c===0?null:delta/Math.abs(c)*100;
        const quantityState=typicalQuantityState(row,tolerances),volumeClass=['matched','tolerance'].includes(quantityState)?'pos':quantityState==='different'?'neg':'',cl=value=>`<div class="cl">${esc(value||'—')}</div>`;
        html+=`<tr class="r ${selected===index?'sel':''}" data-i="${index}" tabindex="0" aria-label="${esc(row.work||row.generatedWork||row.customerWork||'Работа')}"><td class="c">${cl(row.sections||'Все секции')}</td><td class="c">${esc(row.displayCode??row.code??'')}</td><td>${cl(row.work||row.generatedWork||row.customerWork)}</td><td class="c">${esc(c==null?'—':row.unit)}</td><td class="c">${esc(g==null?'—':row.unit)}</td><td class="c ${volumeClass}">${number(c)}</td><td class="c ${volumeClass}">${number(g)}</td><td class="c ${volumeClass}">${delta>0?'+':''}${number(delta)}</td><td class="c ${volumeClass}">${percent>0?'+':''}${number(percent)}${percent==null?'':'%'}</td><td class="c"><span class="pill ${classes[state]}">${labels[state]}</span></td><td class="t">${cl(typicalDeviationReason(row,tolerances))}</td><td class="t">${cl(decisions[review.decision]||'Не рассмотрено')}</td><td class="t">${cl(volumeNote(row,'customer'))}</td><td class="t">${cl(volumeNote(row,'generated'))}</td></tr>`;
        });
      });
      tbody.innerHTML=html||'<tr><td colspan="14">По выбранным условиям позиции не найдены</td></tr>';
      mark();
    }
    function openCard(index){
      selected=index;const row=rows[index],review=typicalReview(row,reviews,tolerances),state=typicalRowState(row,tolerances);
      aside.style.display='block';aside.setAttribute('aria-label','Решение по работе');
      const block=(label,text)=>`<h4>${label}</h4><div class="txt">${esc(text||'—')}</div>`;
      card.innerHTML=`<h3>${esc(row.work||row.generatedWork||row.customerWork)}</h3><div class="hint">${esc(row.displayGroup??row.elementGroup)} · № ${esc(row.displayCode||row.code)} · <span class="pill ${classes[state]}">${labels[state]}</span></div>`+
        (row.displayGroup!==undefined&&row.displayGroup!==row.elementGroup?block('Группа в исходных данных',row.elementGroup):'')+
        (row.inlineResource?block('Ресурс — обоснование проекта',volumeNote(row.inlineResource,'customer'))+block('Ресурс — обоснование расчёта',volumeNote(row.inlineResource,'generated')):'')+
        block('Причина отклонения',typicalDeviationReason(row,tolerances))+
        block('Обоснование — проект',row.customerVolumeSource||row.customerReason)+block('Расчёт — проект',row.customerCalculation)+
        block('Обоснование — расчёт',row.generatedVolumeSource||row.modelReason)+block('Расчёт — расчёт',row.generatedCalculation)+
        `<form><h4><label for="cs">Комментарий эксперта к строке</label></h4><textarea id="cs" name="comment" maxlength="10000" rows="5">${esc(review.comment??(review.reason==='none'?'':reasons[review.reason]||''))}</textarea><h4><label for="ds">Решение эксперта</label></h4><select id="ds" name="decision" required>${options(decisions,review.decision)}</select><button id="saveReview" type="submit">Сохранить решение</button><p id="reviewMessage" role="status"></p></form>`;
      card.querySelector('form').onsubmit=async event=>{
        event.preventDefault();const button=byId('saveReview'),message=byId('reviewMessage'),rowId=row.reviewId;
        button.disabled=true;
        try{
          const response=await fetch(`${API_BASE}/session/${sid}/final-report/review`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({rowId,reason:review.reason||'none',comment:byId('cs').value,decision:byId('ds').value})});
          const result=await response.json();if(!response.ok)throw new Error(result.detail||'Не удалось сохранить решение');
          reviews[rowId]=result;render();message.textContent='Решение сохранено';
        }catch(error){message.textContent=error.message;}finally{button.disabled=false;}
      };
      render();byId('cs').focus();
    }
    tbody.onclick=event=>{const row=event.target.closest('tr.r');if(row)openCard(Number(row.dataset.i));};
    tbody.onkeydown=event=>{if(['Enter',' '].includes(event.key)){const row=event.target.closest('tr.r');if(row){event.preventDefault();openCard(Number(row.dataset.i));}}};
    tbody.addEventListener('mouseover',event=>{
      const d=event.target.closest('.cl');if(!d||d.scrollHeight<=d.clientHeight+1){tip.style.display='none';return;}
      tip.textContent=d.textContent;tip.style.display='block';const b=d.getBoundingClientRect(),w=tip.offsetWidth,h=tip.offsetHeight;
      const x=Math.min(Math.max(8,b.left),innerWidth-w-8);let y=b.bottom+4;if(y+h>innerHeight-8)y=Math.max(8,b.top-h-4);tip.style.left=x+'px';tip.style.top=y+'px';
    });
    tbody.addEventListener('mouseleave',()=>{tip.style.display='none';});
    tbody.addEventListener('mouseout',event=>{if(!event.relatedTarget?.closest?.('.cl'))tip.style.display='none';});
    document.querySelector('[data-export]').onclick=async event=>{
      const button=event.currentTarget;button.disabled=true;
      try{
        const response=await fetch(`${API_BASE}/session/${sid}/final-report/export`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({rowIds:visibleRowIds,tolerances,showEmpty:showEmpty.checked})});
        if(!response.ok){const error=await response.json();throw new Error(error.detail||'Не удалось выгрузить Excel');}
        parent.postMessage({type:'download-final-report',blob:await response.blob()},location.origin);message.textContent=hint;
      }catch(error){message.textContent=error.message;}finally{button.disabled=false;}
    };
    render();
  }
  if(document.getElementById('tb')){
    const receive=event=>{
      if(event.origin!==location.origin||event.source!==parent||event.data?.type!=='final-report-data')return;
      window.removeEventListener('message',receive);mountReport(event.data.data,event.data.sid,event.data.API_BASE);
    };
    window.addEventListener('message',receive);
  }
})();




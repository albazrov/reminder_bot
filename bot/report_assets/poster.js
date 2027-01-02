"use strict";
// Keep the original fields as the source of values, validation and form events.
function installChoiceMenus(){
 if(!HTMLElement.prototype.showPopover)return
 const menu=document.createElement('div')
 menu.id='choicePopup'
 menu.popover='manual'
 menu.setAttribute('role','listbox')
 let field=null,search='',lastKey=0
 const isField=el=>el?.matches?.('select[data-popover]')&&!el.matches(':disabled')
 function close(restore=false){
  if(!field)return
  const previous=field
  previous.getRootNode().removeEventListener('scroll',position,true)
  field=null
  previous.removeAttribute('aria-expanded')
  menu.hidePopover()
  menu.remove()
  if(restore)previous.focus({preventScroll:true})
 }
 function position(){
  if(!field)return
  const rect=field.getBoundingClientRect()
  if(!rect.width||rect.bottom<0||rect.top>innerHeight)return close()
  const width=Math.min(innerWidth-16,Math.max(rect.width,236))
  const below=innerHeight-rect.bottom-14,above=rect.top-14
  menu.style.width=width+'px'
  menu.style.left=Math.max(8,Math.min(rect.left,innerWidth-width-8))+'px'
  const up=below<Math.min(320,menu.scrollHeight+2)&&above>below
  menu.style.maxHeight=Math.min(320,Math.max(60,up?above:below))+'px'
  menu.style.top=(up?rect.top-6-menu.offsetHeight:rect.bottom+6)+'px'
 }
 function focusOption(b){
  if(!b)return
  b.focus({preventScroll:true})
  const top=b.offsetTop,bottom=top+b.offsetHeight
  if(top<menu.scrollTop)menu.scrollTop=top-6
  if(bottom>menu.scrollTop+menu.clientHeight)menu.scrollTop=bottom-menu.clientHeight+6
 }
 function show(el){
  close()
  const source=el
  menu.replaceChildren()
  search=''
  for(const opt of source.options){
   if(opt.hidden)continue
   const b=document.createElement('button')
   b.type='button';b.tabIndex=-1;b.setAttribute('role','option')
   b.textContent=opt.label||opt.value
   b.disabled=opt.matches(':disabled')
   b.setAttribute('aria-selected',String(opt.selected))
   b.onclick=()=>{
    const changed=el.selectedIndex!==opt.index
    close(true)
    if(!changed)return
    el.selectedIndex=opt.index
    for(const type of ['input','change'])el.dispatchEvent(new Event(type,{bubbles:true,composed:true}))
   }
   menu.append(b)
  }
  if(!menu.childElementCount)return
  field=el
  if(el.getRootNode()!==document)el.getRootNode().addEventListener('scroll',position,true)
  el.focus({preventScroll:true})
  el.setAttribute('aria-expanded','true')
  menu.setAttribute('aria-label',el.getAttribute('aria-label')||el.labels?.[0]?.firstChild?.textContent.trim()||'Выберите вариант')
  const scope=el.getRootNode()
  const parent=el.closest('dialog[open]')||(scope===document?document.body:scope)
  parent.append(menu)
  menu.showPopover()
  position()
  focusOption(menu.querySelector('[aria-selected=true]:enabled')||menu.querySelector(':enabled'))
 }
 document.addEventListener('pointerdown',e=>{
  const path=e.composedPath()
  if(field&&!path.includes(menu)&&!path.includes(field))close()
 },true)
 document.addEventListener('mousedown',e=>{
  const el=e.composedPath()[0]
  if(isField(el)&&el.tagName==='SELECT'&&e.button===0)e.preventDefault()
 },true)
 document.addEventListener('click',e=>{
  const el=e.composedPath()[0]
  if(!isField(el))return
  if(el.tagName==='SELECT')e.preventDefault()
  if(field===el)close(true)
  else show(el)
 },true)
 document.addEventListener('keydown',e=>{
  const el=e.composedPath()[0],key=e.key
  if(!field){
   if(!isField(el)||!(['ArrowDown','ArrowUp','F4'].includes(key)||(el.tagName==='SELECT'&&[' ','Enter','Home','End'].includes(key))))return
   e.preventDefault();show(el)
   if(el.tagName==='SELECT'&&!['Home','End'].includes(key))return
  }
  if(key==='Escape'){e.preventDefault();e.stopPropagation();close(true);return}
  if((key==='Enter'||key===' ')&&menu.contains(el)){e.preventDefault();el.click();return}
  if(key==='Tab'){close(true);return}
  const items=Array.from(menu.querySelectorAll('button:enabled'))
  const i=items.indexOf(el)
  if(!items.length)return
  let next
  if(key==='Home')next=items[0]
  else if(key==='End')next=items.at(-1)
  else if(key==='ArrowDown')next=items[(i+1)%items.length]
  else if(key==='ArrowUp')next=items[i<=0?items.length-1:i-1]
  else if(key.length===1&&key!==' '&&!e.ctrlKey&&!e.metaKey){
   search=(Date.now()-lastKey<750?search:'')+key.toLowerCase();lastKey=Date.now()
   next=items.find(b=>b.textContent.toLowerCase().startsWith(search))
  }else return
  e.preventDefault();focusOption(next)
 },true)
 document.addEventListener('scroll',e=>{if(e.target!==menu)position()},true)
 window.addEventListener('resize',position)
 document.addEventListener('close',e=>{if(e.target.contains(field))close()},true)
}
installChoiceMenus()

window.mountPoster = async (main,initData,admin)=>{
  const host=document.createElement("div"), root=host.attachShadow({mode:"open"});
  main.append(host);
  root.append(document.getElementById("posterTemplate").content.cloneNode(true));
  const $=id=>root.getElementById(id);
  const text=(id,value)=>{$(id).textContent=value;};
  let current,stored,wide=false,busy=false,dirty=false,sequence=0,timer;
  const indexed=["freq","day","owner","mode","formats"];
  const api=async(action,body,offset,size,key,signal)=>{
    const upload=action==="upload";
    const response=await fetch("posters?action="+action+(upload?"&revision="+current.revision+"&offset="+offset+"&size="+size:""),{
      method:"POST", signal, headers:{...(key?{"X-Poster-Upload":key}:{}),"X-Telegram-Init-Data":initData,"Content-Type":upload?"application/octet-stream":"application/json"},
      body:upload?body:JSON.stringify(body)
    });
    const data=response.ok?await response.json():await response.json().catch(()=>({}));
    if(!response.ok){
      const error=Error(data.error||"Афиша недоступна. Проверьте подключение и права.");
      error.field=data.field;error.status=response.status;
      throw error;
    }
    return data;
  };
  const val=id=>$(id).value.trim(),on=id=>$(id).checked;
function el(tag,label,cls){
 const node=document.createElement(tag);node.textContent=label||'';node.className=cls||'';return node
}
const editor=$('rCaption'),dialog=$('rLink')
// Keep the editable selection in the document even in WebViews without ShadowRoot.getSelection.
const slot=el("slot")
slot.name=editor.slot="caption"
editor.replaceWith(slot)
host.append(editor)
// The editable is slotted into the shadow tree. Use composed order, including
// the slot, so the browser cannot tab into Telegram outside the iframe.
function dialogKeys(event){
 const path=event.composedPath()
 const top=dialog.open?dialog:$('edit')
 if(!top.open||!path.includes(top)||event.defaultPrevented)return
 if(event.key==='Escape'){
   event.preventDefault()
   event.stopPropagation()
   top.close()
   if(top===dialog){
     restore()
     if(!anchor)$('rTools').querySelector('[data-c=link]').focus()
   }else $(editingReading?'readingCaption':'editCaption').focus()
   return
 }
 if(event.key!=='Tab'||event.altKey||event.ctrlKey||event.metaKey)return
 const fields=[...top.querySelectorAll('button,input,select,textarea,slot,a[href],[tabindex]')]
   .map(node=>node.tagName==='SLOT'?editor:node)
   .filter(node=>(node===editor||node.tabIndex>=0)&&!node.matches(':disabled')&&!node.closest('[inert],[hidden]')&&
     node.getClientRects().length&&getComputedStyle(node).visibility==='visible')
 if(!fields.length)return
 const pos=fields.indexOf(path[0])
 if(path[0]===editor)remember()
 if(pos<0||(event.shiftKey?pos===0:pos===fields.length-1)){
   event.preventDefault()
   fields[event.shiftKey?fields.length-1:0].focus()
 }
}
root.addEventListener('keydown',dialogKeys)
let range,anchor
const cloneNodes=node=>Array.from(node.childNodes,n=>n.cloneNode(true))
let savedCaption=cloneNodes(editor)
function caption(out,source=savedCaption,period=$('period').textContent){
 out.replaceChildren(...source.map(n=>n.cloneNode(true)))
 const walker=document.createTreeWalker(out,NodeFilter.SHOW_TEXT)
 while(walker.nextNode())walker.currentNode.data=walker.currentNode.data.replaceAll('{период}',period)
}
function sample(){
 caption($('sample'),Array.from(editor.childNodes),editingReading?readingPeriod||'{период}':$('period').textContent)
 $('rTools').querySelector('[data-c=period]').disabled=editor.textContent.includes('{период}')
 for(const cmd of ['bold','italic','underline']){
   $('rTools').querySelector('[data-c="'+cmd+'"]').setAttribute('aria-pressed',String(document.queryCommandState(cmd)))
 }
}
$('editCaption').onclick=()=>openCaption(false)
function openCaption(plan){
 editingReading=plan
 text('editTitle',plan?'Подпись к альбому':'Подпись к афише')
 editor.setAttribute('aria-label',$('editTitle').textContent)
 editor.replaceChildren(...(plan?readingNodes:savedCaption).map(n=>n.cloneNode(true)))
 $('edit').showModal()
 range=document.createRange();range.selectNodeContents(editor);range.collapse(false)
 restore();sample()
}
$('back').onclick=()=>$('edit').close()
$('apply').onclick=()=>{
 if(editingReading){
  readingNodes=cloneNodes(editor)
  $('edit').close()
  readingSummary()
  text('rMessage','Изменения не сохранены.')
  return
 }
 savedCaption=cloneNodes(editor)
 $('edit').close();change()
}
const selection=()=>window.getSelection()
function remember(){
 const s=selection()
 if(s.rangeCount&&editor.contains(s.getRangeAt(0).commonAncestorContainer))range=s.getRangeAt(0).cloneRange()
}
editor.oninput=editor.onkeyup=editor.onmouseup=editor.ontouchend=()=>{remember();sample()}
function restore(){
 editor.focus()
 const s=selection()
 s.removeAllRanges();s.addRange(range)
}
function editLink(a){
 anchor=a
 $('rUrl').setCustomValidity('');$('rText').setCustomValidity('')
 if(a)range.selectNode(a)
 $('rText').value=a?a.textContent:range.toString()
 $('rUrl').value=a?a.href:''
 $('rRemove').hidden=!a
 dialog.showModal()
}
editor.onclick=e=>{
 const a=e.target.closest('a')
 if(a){e.preventDefault();range=document.createRange();editLink(a)}
}
editor.onpaste=e=>{e.preventDefault();document.execCommand('insertText',false,e.clipboardData.getData('text/plain'))}
editor.ondrop=e=>e.preventDefault()
$('rTools').onpointerdown=e=>{remember();e.preventDefault()}
$('rTools').onmousedown=e=>e.preventDefault()
$('rTools').onclick=e=>{
 const cmd=e.target.closest('button')?.dataset.c
 if(!cmd)return
 remember()
 if(!editor.contains(range.commonAncestorContainer)){range.selectNodeContents(editor);range.collapse(false)}
 if(cmd==='link')return editLink(range.startContainer.parentElement?.closest('a'))
 restore()
 if(cmd==='period'){
   // Preserve native Undo where supported. Embedded browsers can reject insertText.
   const before=editor.innerHTML
   if(document.execCommand('insertText',false,'{период}')||editor.innerHTML!==before){
     remember();sample();return
   }
   const token=document.createTextNode('{период}')
   range.deleteContents();range.insertNode(token);range.setStartAfter(token);range.collapse(true)
   restore()
 }
 else document.execCommand(cmd)
 sample()
}
$('rCancel').onclick=()=>{dialog.close();restore()}
function replaceLink(remove){
 const a=document.createElement('a')
 a.href=val('rUrl');a.target='_blank';a.rel='noopener noreferrer'
 dialog.close();restore()
 if(anchor){
   if(remove){
     const last=anchor.lastChild
     anchor.replaceWith(...anchor.childNodes)
     if(last)range.setStartAfter(last)
   }else{
     anchor.href=a.href
     if(anchor.textContent!==val('rText'))anchor.textContent=val('rText')
     range.setStartAfter(anchor)
   }
 }else{
   if(range.toString()===val('rText'))a.append(range.extractContents())
   else{range.deleteContents();a.textContent=val('rText')}
   range.insertNode(a);range.setStartAfter(a)
 }
 range.collapse(true);restore();sample()
}
$('rRemove').onclick=()=>replaceLink(true)
$('rUrl').oninput=$('rText').oninput=e=>e.target.setCustomValidity('')
dialog.querySelector('form').onsubmit=e=>{
 e.preventDefault()
 if(!val('rText')){$('rText').setCustomValidity('Введите текст ссылки');$('rText').reportValidity();return}
 const address=new URL(val('rUrl'))
 if(address.username||address.password){
   $('rUrl').setCustomValidity('Укажите HTTPS-адрес без логина и пароля');$('rUrl').reportValidity();return
 }
 replaceLink(false)
}
    $("chooseUpload").disabled=!admin;
    $("chooseUpload").onclick=()=>$("upload").click();
    $("upload").onchange=async()=>{
      const file=$("upload").files[0];
      if(!file)return;
      text("selectedFile",file.name);
      if(file.size>64*1024**2)return text("report","Размер пакета превышает 64 МБ");
      if(!confirm("Заменить оба шаблона и приостановить выпуск?"))return;
      $("chooseUpload").disabled=true;
      try{
        const step=120*1024;
        let key;
        for(let offset=0;offset<file.size;offset+=step){
          text("report","Загрузка · "+Math.floor(100*offset/file.size)+"%");
          const part=await api("upload",file.slice(offset,offset+step),offset,file.size,key);
          key=part.key;
        }
        location.reload();
      }catch(e){text("report",e.message);}
      finally{$("chooseUpload").disabled=false;$("upload").value="";}
    };

// Only text and the four supported attributes cross the API boundary.
function runs(nodes){
 const parts=[]
 function push(text,marks="",url=""){
   if(!text)return
   const prev=parts.at(-1)
   if(prev&&prev.marks===marks&&prev.url===url)prev.text+=text
   else parts.push({text,marks,url})
 }
 function visit(node,marks="",url=""){
   if(node.nodeType===3)return push(node.data,marks,url)
   if(node.nodeType!==1)return
   if(node.tagName==="BR")return push("\n")
   if(["DIV","P"].includes(node.tagName)&&parts.length&&!parts.at(-1).text.endsWith("\n"))push("\n")
   const extra=({B:"b",STRONG:"b",I:"i",EM:"i",U:"u",S:"s",STRIKE:"s"})[node.tagName]||""
   const style=node.style
   const css=(style.fontWeight==="bold"||Number(style.fontWeight)>=600?"b":"")+
     (style.fontStyle==="italic"?"i":"")+(style.textDecoration.includes("underline")?"u":"")+(style.textDecoration.includes("line-through")?"s":"")
   const next=[..."bius"].filter(k=>(marks+extra+css).includes(k)).join("")
   for(const child of node.childNodes)visit(child,next,node.tagName==="A"?node.href:url)
 }
 nodes.forEach(n=>visit(n))
 return parts
}
function fromRuns(parts){
 return parts.map(part=>{
   let node=document.createTextNode(part.text)
   for(const tag of "bius")if(part.marks.includes(tag)){
     const wrapper=el(tag);wrapper.append(node);node=wrapper
   }
   if(part.url&&/^https:\/\//i.test(part.url)){
     const a=el("a");a.href=part.url;a.target="_blank";a.rel="noopener noreferrer";a.append(node);node=a
   }
   return node
 })
}
let readingState,readingNodes=[],readingPeriod='',editingReading=false,readingRequest=0
const days=['Понедельник','Вторник','Среда','Четверг','Пятница','Суббота','Воскресенье']
days.forEach(day=>$('rDay').add(new Option(day)))
function readingConfig(){
 const rich=runs(readingNodes)
 return {root:val('rRoot').replace(/\/+$/,''),tg:val('rId'),max:val('rMax'),day:$('rDay').selectedIndex,
   time:val('rTime'),photos:on('rPhotos'),enabled:on('rEnabled'),rich,caption:rich.map(r=>r.text).join('')}
}
let readingUnconfirmed
let readingTimer,readingPoll,readingBusy=false,readingChecking=false,readingClean='',readingView,readingCommand
function stopReading(){
 clearTimeout(readingTimer)
 readingPoll?.abort()
 readingPoll=null
}
function readingDirty(){
 return readingState&&readingClean!==JSON.stringify(readingConfig())
}
function readingActions(){
 const release=readingView?.release
 if(!release)return
 const locked=readingBusy||release.busy||readingDirty()||readingView.revision!==readingState.revision
 $('rNow').hidden=!release.action
 $('rNow').disabled=locked
 $('rSave').disabled=readingBusy||release.busy||readingView.revision!==readingState.revision
 $('checkReading').disabled=readingBusy||release.busy||readingChecking
 text('rNow',release.action==='reading-retry'?'Повторить отправку':'Отправить сейчас')
 for(const b of $('rRoutes').querySelectorAll('button'))b.disabled=locked
}
function readingDelivery(data){
 const r=data.release
 if(!r)return
 if(readingView&&(readingView.release?.serial!==r.serial||readingView.revision!==data.revision||readingView.release?.week!==r.week)){
   $('rTiles').replaceChildren()
   text('rStatus','Нет просмотра')
 }
 readingView=data
 text('rConnection','')
 if(readingUnconfirmed&&!r.busy){
   const {week,serial,routes,revision}=readingUnconfirmed
   if(week!==r.week||revision!==data.revision||
      (r.serial>serial&&routes.every(dest=>r.rows.some(row=>row.dest===dest&&row.state!=='pending')))){
     readingUnconfirmed=null
   }
 }
 text('rUncertain',readingUnconfirmed||r.rows.some(row=>row.state==='pending')?
      'Проверьте результат в канале. Не отправляйте повторно.':'')
 $('rDelivery').hidden=false
 text('rRelease',data.period||r.week)
 text('rPhase',readingBusy&&!r.busy?'Проверяем результат…':r.phase)
 const files=data.checks||r.files
 const names=['Светлый.png','Тёмный.png','Облака.png']
 const checked=names.filter(name=>files[name]==='✓').length
 text('rChecks','Яндекс Диск · Проверено '+checked+' из 3\n'+names.map(name=>name.slice(0,-4)+' · '+(files[name]||'Нет проверки')).join('\n'))
 $('rRoutes').replaceChildren(...r.rows.map(row=>{
   const box=el('div')
   box.append(el('b',row.channel+' · '+row.label),el('small',[row.recipient,row.time,row.confirmed?row.confirmed+' из 3':''].filter(Boolean).join(' · ')))
   if(row.reason)box.append(el('small',row.reason))
   if(row.retryAt)box.append(el('small','Повтор · '+row.retryAt))
   if(row.state==='pending'&&!row.locked){
     const b=el('button','Проверить результат')
     b.onclick=()=>confirmReading(row)
     box.append(b)
   }
   return box
 }))
 text('rAttempt',r.attempt?'Последняя попытка · '+r.attempt:'')
 text('rLast',r.last?'Последняя публикация · '+r.last:'')
 text('rNext',data.config.enabled?'Следующий запуск по сохранённому расписанию · '+data.due:'Автопубликация выключена')
 $('rHistory').replaceChildren(...r.history.map(h=>{
   const li=el('li')
   li.append(el('small',[h.time,h.week,h.channel,h.recipient,h.attempt?'Попытка '+h.attempt:''].filter(Boolean).join(' · ')),el('div',h.event))
   return li
 }))
 if(!r.history.length)$('rHistory').append(el('li',data.status||'Публикаций пока нет.'))
 readingActions()
 if(readingCommand&&(readingCommand.body.serial!==r.serial||readingCommand.body.week!==r.week||
    readingCommand.body.revision!==data.revision||r.busy))$('rConfirm').close()
}
function planReadingPoll(){
 clearTimeout(readingTimer)
 if(host.isConnected&&!document.hidden&&!$('reading').hidden&&readingState)
   readingTimer=setTimeout(refreshReading,readingBusy||readingView?.release?.busy?3500:30000)
}
async function refreshReading(){
 if(!readingState||!host.isConnected||document.hidden||$('reading').hidden||$('reading').inert)return
 stopReading()
 const controller=readingPoll=new AbortController()
 const timeout=setTimeout(()=>controller.abort(),10000)
 try{
   const data=await api('reading-status',{},undefined,undefined,undefined,controller.signal)
   if(controller!==readingPoll||!data.release)return
   if(data.revision!==readingState.revision){
     text('rMessage','Настройки изменились. Сверьте изменения и обновите страницу.')
   }else if(!readingDirty()){
     if(data.folder!==$('rPath').textContent){
       clearReading()
       readingPeriod=data.period||''
       text('rPeriod',data.period||'Следующая неделя')
       text('rPath',data.folder||'Проверьте год и папку')
       readingSummary()
     }
     text('rDue',data.config.enabled?'Следующий запуск · '+data.due:'Автопубликация выключена')
   }
   if(data.folder===readingView?.folder&&data.revision===readingView.revision&&
      data.release.serial===readingView.release?.serial&&!data.release.busy&&!readingView.release?.busy)
     data.checks=readingView.checks
   readingDelivery(data)
 }catch(e){
   if(readingPoll===controller)text('rConnection','Не удалось обновить статус. Проверьте соединение и историю.')
 }finally{
   clearTimeout(timeout)
   if(controller===readingPoll){readingPoll=null;planReadingPoll()}
 }
}
function confirmReading(row){
 const data=readingView,r=data.release
 if((!row&&!r.action)||readingBusy||r.busy||readingDirty()||data.revision!==readingState.revision)return
 const action=row?'reading-resolve':r.action
 const rows=row?[row]:r.rows.filter(item=>!item.locked&&!['sent','pending'].includes(item.state))
 readingCommand={action,body:{revision:data.revision,week:r.week,serial:r.serial,confirm:true,dest:row?.dest,routes:rows.map(item=>item.dest)}}
 text('rTitle',row?'Сверить результат с каналом':action==='reading-send'?'Отправить план сейчас?':'Повторить отправку?')
 text('rWhen',data.period||r.week)
 text('rSource',data.folder||'')
 text('rDestinations',rows.map(item=>item.channel+' · '+item.recipient+' · '+
   (data.config.photos?'Фото':item.dest==='max'?'Документы · осталось '+(3-item.confirmed):'Альбом из трёх PNG')).join('\n'))
 caption($('rReviewCaption'),readingNodes,data.period||'{период}')
 $('rCountLabel').hidden=!row
 if(row){
   const counts=row.dest==='max'&&!data.config.photos?[0,1,2,3].filter(n=>n>=row.confirmed):[0,3]
   $('rCount').replaceChildren(new Option('Выберите результат',''),...counts.map(n=>new Option(n+' из 3',n)))
 }
 text('rCaution',row?'Сначала откройте канал и сверьте файлы по порядку. Повтор потребует отдельного подтверждения.':
   'Проверим файлы и права. Уже доставленные файлы пропустим. Расписание сохранится.')
 text('rOK',row?'Подтвердить сверку':action==='reading-send'?'Отправить сейчас':'Повторить')
 $('rOK').disabled=!!row
 $('rConfirm').showModal()
}
$('rCount').onchange=()=>{$('rOK').disabled=!$('rCount').value}
$('rBack').onclick=()=>$('rConfirm').close()
$('rConfirm').onclose=()=>{readingCommand=null}
$('rNow').onclick=()=>confirmReading()
$('rRefresh').onclick=refreshReading
$('rOK').onclick=async()=>{
 if(!readingCommand||readingBusy||!$('rConfirm').open)return
 const {action,body}=readingCommand
 if(action==='reading-resolve'){
   if(!$('rCount').value)return
   body.received=Number($('rCount').value)
 }
 $('rConfirm').close()
 stopReading()
 ++readingRequest
 readingChecking=false
 readingBusy=true
 readingActions()
 text('rPhase','Проверяем результат…')
 text('rMessage','')
 planReadingPoll()
 const controller=new AbortController()
 const timeout=setTimeout(()=>controller.abort(),45000)
 try{
   const data=await api(action,body,undefined,undefined,undefined,controller.signal)
   const currentRelease=readingView.release
   if(data.revision===readingView.revision&&data.release.week===currentRelease.week&&
      data.release.serial>=currentRelease.serial){
     stopReading()
     readingDelivery(data)
   }
 }catch(e){
   if(e.status&&e.status<500)text('rMessage',e.message)
   else{
     readingUnconfirmed=body
     text('rUncertain','Проверяем результат. Не отправляйте повторно.')
   }
 }finally{
   clearTimeout(timeout)
   readingBusy=false
   readingActions()
   if(readingView)text('rPhase',readingView.release.phase)
   await refreshReading()
 }
}


function readingSummary(){
 readingActions()
 const c=readingConfig()
 text('rSummary',[c.tg&&'Telegram · '+c.tg,c.max&&'MAX · '+c.max+(c.photos?'':' · 3 отдельных сообщения'),
  days[c.day]+' · '+c.time+' мск',c.photos?'Фото с предпросмотром':'3 PNG без сжатия',
  c.enabled?'Еженедельно':'Автопубликация выключена'].filter(Boolean).join('\n'))
 caption($('readingCaption'),readingNodes,'{период}')
 caption($('rPreview'),readingNodes,readingPeriod||'{период}')
}
function clearReading(){
 $('rTiles').replaceChildren()
 readingPeriod=''
 text('rStatus','Нет проверки')
 text('rPeriod','Следующая неделя')
 text('rPath','Проверьте папку')
}
function readingReady(ready){
 for(const control of $('reading').querySelectorAll('input,select,button'))control.disabled=!ready
 $('rRetry').hidden=ready||$('reading').hidden
}
async function requestReading(action){
 if(action==='reading'){
  readingReady(false)
  $('rRetry').hidden=true
 }
 stopReading()
 const seq=++readingRequest
 const preview=action==='reading-preview'
 readingChecking=preview
 if(preview){
  planReadingPoll()
  $('rTiles').replaceChildren()
  text('rStatus','Нет проверки')
 }else $('reading').inert=true
 text('rMessage',preview?'Проверяем файлы…':'')
 $('checkReading').disabled=true
 try{
  const result=await api(action,readingState?{revision:readingState.revision,config:readingConfig()}: {})
  if(seq!==readingRequest)return
  if(preview&&result.release&&(result.revision!==readingView?.revision||
     result.release.week!==readingView.release?.week||result.release.serial!==readingView.release?.serial||
     readingView.release?.busy)){
    if(result.revision===readingView?.revision)text('rMessage','Выпуск изменился. Проверьте файлы ещё раз.')
    return
  }
  const c=result.config
  if(!preview){
   readingState=result
   for(const [id,value] of Object.entries({rRoot:c.root,rTime:c.time,rId:c.tg,rMax:c.max}))$(id).value=value
   $('rDay').selectedIndex=c.day
   $('rEnabled').checked=c.enabled
   $(c.photos?'rPhotos':'rFiles').checked=true
   readingNodes=fromRuns(c.rich)
   readingClean=JSON.stringify(readingConfig())
  }
  if(action!=='reading-save'||result.folder!==$('rPath').textContent)clearReading()
  readingPeriod=result.period
  text('rPeriod',result.period||'Следующая неделя')
  text('rPath',result.folder||'Проверьте год и папку')
  text('rDue',readingDirty()?'Предпросмотр без сохранения':c.enabled?'Следующий запуск · '+result.due:'Автопубликация выключена')
  if(!preview||!readingDirty())readingDelivery(result)
  if(result.images){
   text('rStatus','3 из 3 PNG')
   result.images.forEach((src,i)=>{
    const name=['Светлый','Тёмный','Облака'][i]
    const b=el('button'),pic=el('img')
    pic.src='data:image/jpeg;base64,'+src;pic.alt=''
    b.append(pic,name);$('rTiles').append(b)
    b.onclick=()=>{$('rPicture').querySelector('img').src=pic.src;$('rPicture').showModal()}
   })
  }
  readingSummary()
  text('rMessage',result.warning||(action==='reading-save'?'Настройки сохранены.':''))
  if(action==='reading'){
   readingReady(true);readingActions()
   if(!result.release?.busy)void requestReading('reading-preview')
  }
 }catch(e){
  if(seq===readingRequest){
   text('rMessage',e.message)
   if(!readingState)readingReady(false)
  }
 }
 finally{
  if(!preview)$('reading').inert=false
  if(seq===readingRequest&&readingState){
   readingChecking=false
   readingActions()
   planReadingPoll()
  }
 }
}
function switchPlan(plan){
 $('reading').hidden=!plan
 for(const n of root.querySelectorAll('main>header,main>#tabs,main>.grid'))n.hidden=plan
 $('rPlan').classList.toggle('active',plan)
 $('rSchedule').classList.toggle('active',!plan)
 $('rRetry').hidden=true
 if(plan){stopTracking();refreshReading()}else{stopReading();resumeTracking()}
 if(plan&&!readingState&&!$('reading').inert)requestReading('reading')
}
$('rSchedule').onclick=()=>switchPlan(false)
$('rPlan').onclick=()=>switchPlan(true)
$('rClose').onclick=()=>$('rPicture').close()
$('reading').oninput=e=>{
 if(['rDay','rRoot','rTime'].includes(e.target.id)){
  ++readingRequest;readingChecking=false;clearReading();text('rDue','');planReadingPoll()
 }
 text('rMessage','Изменения не сохранены.')
 readingSummary()
}
$('rRetry').onclick=()=>requestReading('reading')
$('checkReading').onclick=()=>requestReading('reading-preview')
$('rSave').onclick=()=>requestReading('reading-save')
$('readingCaption').onclick=()=>openCaption(true)

const dateOf=iso=>new Date(iso+"T00:00:00Z")
const shift=(date,weeks)=>new Date(+date+weeks*604800000)
const fmt=d=>d.toLocaleDateString("ru-RU",{day:"numeric",month:"long",timeZone:"UTC"})
// Use the last server occurrence for an unchanged cadence. New schedules start in Moscow.
function localDates(c){
 // During conflict recovery fresh settings can be newer than the last rendered draft.
 const baseline=stored.revision>current.revision?stored:current
 const moscow=baseline.moscow
 const reset=["freq","day","time"].some(k=>stored.config[k]!==c[k])||stored.config.paused&&!c.paused
 let date=baseline.savedDatesByLead?.[c.lead]||baseline.date
 if(reset&&moscow){
   const day=dateOf(moscow.slice(0,10))
   if(c.freq!==2){
     day.setUTCDate(day.getUTCDate()+(c.day+8-day.getUTCDay())%7)
     if(day.toISOString().slice(0,10)===moscow.slice(0,10)&&c.time<moscow.slice(11))
       day.setUTCDate(day.getUTCDate()+7*(1+c.freq))
   }
   date=day.toISOString().slice(0,10)
 }
 const sunday=dateOf(date)
 sunday.setUTCDate(sunday.getUTCDate()+(7-sunday.getUTCDay())%7)
 const start=shift(sunday,c.weeks).toISOString().slice(0,10)
 const at=new Date(date+"T"+(c.time||"00:00")+"Z")
 const stamp=d=>d.toLocaleDateString("ru-RU",{timeZone:"UTC"})+" · "+d.toISOString().slice(11,16)+" мск"
 return {config:c,date,start,publish:stamp(at),prepare:stamp(new Date(+at-c.lead*3600000))}
}
function calendar(data){
 const c=data.config, first=dateOf(data.start), pub=dateOf(data.date)
 const base=shift(first,-c.weeks).toISOString()
 if($("first").dataset.base!==base){
   $("first").dataset.base=base
   $("first").replaceChildren()
   for(let i=0;i<=8;i++){
     const d=shift(first,i-c.weeks)
     $("first").add(new Option(fmt(d)+" "+d.getUTCFullYear()+(i?"":" · ближайшее"),i))
   }
 }
 $("first").value=String(c.weeks)
 const period=d=>fmt(d)+(c.count>1?" — "+fmt(shift(d,c.count-1)):"")
 const line=n=>fmt(shift(pub,n))+" → "+period(shift(first,n))
 text("examples",c.freq===2?"По команде → "+period(first):line(0)+"\n"+line(1+c.freq))
 text("period",period(first));text("year",first.getUTCFullYear())
 text("when",c.freq===2?"По запросу":data.prepare)
 text("publish",c.freq===2?"Вручную":data.publish)
 text("interval",c.freq===2?"":(c.freq?"Раз в две недели по ":"Еженедельно по ")+
   ["понедельникам","вторникам","средам","четвергам","пятницам","субботам","воскресеньям"][c.day])
 text("recipient",c.owner?"Администраторам «Собрания»":"Вам в личные сообщения")
 text("policy",c.freq===2?"Отправка по кнопке «Отправить сейчас».":c.mode?
   "После сохранения бот отправит афишу автоматически.":"Для каждого выпуска нужно отдельное одобрение.")
}
function field(row,title,input){
 const label=el("label",title);label.append(input);row.append(label);return label
}
function entry(list){
 const row=el("div","","entry"),remove=el("button","Удалить")
 remove.onclick=()=>{row.remove();change()}
 $(list).append(row)
 return {row,remove}
}
function addChat(route={cid:"",topic:0}){
 const {row,remove}=entry("routes")
 const chat=el("select"),cid=el("input"),topic=el("select"),id=el("input"),info=el("output")
 chat.add(new Option("Указать ID вручную",""))
 const choices=new Map(stored.choices.map(x=>[x.cid,x.name]))
 stored.config.routes.forEach((r,i)=>{if(stored.labels[i])choices.set(r.cid,stored.labels[i].replace(/( · (?:Супергруппа|Группа|Канал)) · .+$/,"$1"))})
 for(const [key,name] of choices)chat.add(new Option(name,key))
 chat.value=choices.has(route.cid)?route.cid:""
 cid.placeholder="-1001234567890";cid.value=route.cid
 field(row,"Группа или канал",chat)
 const custom=field(row,"ID группы или канала",cid)
 const topicLabel=field(row,"Тема",topic),manual=field(row,"ID темы",id)
 const name=el("input"),nickname=field(row,"Название темы",name)
 name.maxLength=128;name.value=route.name||""
 id.inputMode="numeric";id.placeholder="Например, 125"
 function topics(value){
   custom.hidden=!!chat.value
   topic.replaceChildren(new Option("Общая тема","0"))
   const known=new Map()
   for(const x of stored.choices)if(x.cid===cid.value.trim()&&x.topic)known.set(x.topic,x.name)
   for(const [key,name] of known)topic.add(new Option(name,key))
   topic.add(new Option("Указать ID темы","custom"))
   topic.value=value&&(name.value||!known.has(value))?"custom":String(value)
   id.value=value?String(value):""
   nickname.hidden=manual.hidden=topic.value!=="custom"
   topicLabel.hidden=false
 }
 topics(route.topic)
 chat.oninput=()=>{name.value="";cid.value=chat.value;topics(0)}
 cid.oninput=()=>{name.value="";topics(0)}
 id.oninput=()=>{name.value=""}
 topic.oninput=()=>{nickname.hidden=manual.hidden=topic.value!=="custom"}
 const send=el('select')
 send.dataset.popover=chat.dataset.popover=topic.dataset.popover=''
 send.className='sendAs'
 send.add(new Option('Фото с предпросмотром'))
 send.add(new Option('Файл PNG без сжатия'))
 send.selectedIndex=route.sendAs??stored.config.sendAs
 field(row,'Способ отправки',send)
 row.read=()=>({sendAs:send.selectedIndex,cid:cid.value.trim(),...(topic.value==="custom"&&name.value.trim()?{name:name.value.trim()}:{}),topic:topic.value==="custom"?(/^[1-9]\d*$/.test(id.value.trim())?Number(id.value):-1):Number(topic.value)})
 row.report=(label,error)=>{
   cid.setAttribute("aria-invalid",String(!!error))
   info.textContent=error||label;info.classList.toggle("error",!!error)
   topicLabel.hidden=!!label&&label.endsWith(" · Канал")&&!row.read().topic
 }
 info.setAttribute("aria-live","polite")
 row.append(info,remove)
}
function folderPath(value){
 // PDF copies may wrap after a slash. Never join separate absolute paths.
 const trimmed=value.trim()
 if(trimmed.includes(" и добавить /")||/[^/\s][ \t]*[\r\n]+\s*\//.test(trimmed))return trimmed
 return trimmed.split("/").map(part=>part.trim()).join("/").replace(/\/+$/,"")
}
function tokens(input){
 const box=el('details','','variables')
 const summary=el('summary','Вставить переменную')
 const bar=el('div','','tokens')
 box.append(summary,bar)
 summary.onmousedown=e=>e.preventDefault()
 for(const name of ['год','месяц','папка месяца','дата','начало','конец','формат']){
   const b=el('button')
   b.dataset.insert=name
   b.onmousedown=e=>e.preventDefault()
   b.onclick=()=>{
     input.setRangeText('{'+name+'}',input.selectionStart,input.selectionEnd,'end')
     input.focus()
     input.dispatchEvent(new Event('input',{bubbles:true}))
   }
   bar.append(b)
 }
 input.closest('label').after(box)
}
tokens($('file'))
function addFolder(path=stored.standard){
 const {row,remove}=entry("folders")
 const input=el("textarea");input.rows=4;input.value=path
 field(row,"Полный путь к папке",input)
 tokens(input)
 input.onblur=()=>{if(input.value!==folderPath(input.value))input.value=folderPath(input.value)}
 const reset=el("button","Вернуть стандартный путь")
 reset.onclick=()=>{input.value=stored.standard;change()}
 row.append(reset,remove)
}
function config(){
 const c={...stored.config}
 for(const k of indexed)c[k]=$(k).selectedIndex
 for(const k of ["paused","tg","disk"])c[k]=on(k)
 c.count=+val("count");c.time=val("time");c.lead=+val("lead");c.weeks=+val("first")
 c.file=val("file")
 c.folders=[...$("folders").querySelectorAll("textarea")].map(e=>folderPath(e.value)).filter(path=>c.disk||path)
 c.routes=[...$("routes").children].map(r=>r.read())
 if(!c.tg)c.routes=c.routes.filter(r=>/^-[1-9]\d*$/.test(r.cid)&&r.topic>=0)
 c.sendAs=c.routes[0]?.sendAs??stored.config.sendAs
 c.cid=c.routes[0]?.cid||""
 c.rich=runs(savedCaption);c.caption=c.rich.map(r=>r.text).join("")
 return c
}
function previewPaths(c,start){
 const iso=d=>d.toISOString().slice(0,10),date=iso(start)
 const month=start.toLocaleString("ru-RU",{month:"long",timeZone:"UTC"}).toUpperCase()
 const tags={год:date.slice(0,4),месяц:date.slice(5,7),начало:date,конец:iso(shift(start,c.count-1)),
   дата:date.split("-").reverse().join("."),"папка месяца":date.slice(5,7)+" "+month+" "+date.slice(0,4)}
 for(const b of root.querySelectorAll('[data-insert]')){
   const name=b.dataset.insert
   b.textContent='{'+name+'} · '+(tags[name]||(c.formats===2?'1x1':'16x9'))
 }
 const files=c.folders.filter(Boolean).flatMap(dir=>[["16x9"],["16x9","1x1"],["1x1"]][c.formats].map(f=>
    (dir+"/"+c.file).replace(/\{([^}]+)\}/g,(m,k)=>k==="формат"?f:Object.hasOwn(tags,k)?tags[k]:m)))
 text("paths",files.join("\n\n"))
}
let decoded,decodedKey
function art(){
 if(!decoded)return
 $("art").classList.toggle("wide",wide)
 $("art").replaceChildren(wide?decoded.slide:decoded.tg)
 $("slidePreview").src=decoded.slide.src
}
async function decodePair(data){
 if(!data.images?.slide||!data.images?.tg)throw Error("Нет изображений")
 const pair={slide:new Image(),tg:new Image()}
 await Promise.all(Object.entries(pair).map(async ([name,img])=>{
   img.alt=data.period
   img.src="data:image/jpeg;base64,"+data.images[name]
   await img.decode()
 }))
 return pair
}
function notice(msg,error=false){
 text("notice",msg);$("notice").classList.toggle("error",error)
}
function folderNames(paths,index){
 const parents=[...new Set(paths.map(p=>p.slice(0,p.lastIndexOf('/'))))]
 return (index===undefined?parents:[paths[index].slice(0,paths[index].lastIndexOf("/"))]).map(path=>{
   const parts=path.split('/').filter(Boolean)
   let n=2
   while(n<parts.length&&parents.some(other=>other!==path&&other.endsWith('/'+parts.slice(-n).join('/'))))n++
   return parts.slice(-n).join(' / ')
 }).join('\n')
}
function deliveryState(c,tgError='',diskError=''){
 for(const [id,enabled,error] of [['telegramState',c.tg,tgError],['diskState',c.disk,diskError]]){
   text(id,error||(enabled?'Включено':'Выключено'))
   $(id).classList.toggle('error',!!error)
 }
}
function lock(){
 for(const id of ["save","now","approve","retryWindow","ok"])$(id).disabled=true
}
// This local reminder never grants permission to resend. Store only a revision,
// scoped to the viewer and this release, never Telegram credentials or error text.
const dismissRepeat=el("button","Историю проверил · скрыть предупреждение")
dismissRepeat.hidden=true
$("releaseHistory").append(dismissRepeat)
function repeatStorage(data,revision){
 try{
   const viewer=window.Telegram?.WebApp?.initDataUnsafe?.user?.id
   const storage=viewer?localStorage:sessionStorage
   const key=["poster-repeat",viewer||"session",data.start,data.at,data.fingerprint].join(":")
   const saved=storage.getItem(key)
   if(revision===undefined){
     if(saved!==null&&/^\d+$/.test(saved)&&Number.isSafeInteger(+saved))return +saved
   }else if(revision===null){
     if(saved!==null&&+saved<=data.pendingRepeat?.revision)storage.removeItem(key)
   }else storage.setItem(key,String(Math.max(revision,Number(saved)||0)))
 }catch{} // Some WebViews disable browser storage. Retain the in-memory warning.
}
function clearRepeat(data){
 repeatStorage(data,null)
 delete data.pendingRepeat
 dismissRepeat.hidden=true
}
dismissRepeat.onclick=()=>{
 if(!current?.pendingRepeat||dirty||busy)return
 clearRepeat(current)
 displayDelivery(current,current.delivery)
}
let deliveryTimer,deliveryRequest
function stopTracking(){
 clearTimeout(deliveryTimer)
 deliveryRequest?.abort()
 deliveryRequest=null
}
function scheduleStatus(ms){
 clearTimeout(deliveryTimer)
 if(host.isConnected&&!document.hidden&&$("reading").hidden&&stored?.delivery)
   deliveryTimer=setTimeout(()=>syncDelivery(),ms)
}
function historyRows(entries){
 const rows=entries.map(entry=>{
   const li=el("li")
   if(entry.time)li.append(el("small",[entry.event,entry.time,entry.author].filter(Boolean).join(" · ")))
   li.append(entry.text)
   return li
 })
 $("log").replaceChildren(...rows)
}
function displayDelivery(data,live){
 const {phase,items,approved,author,approvedAt}=live
 const c=data.config
 const title={approval:"Ждёт одобрения",scheduled:"Ожидает публикации",preparing:"Подготовка к отправке",
   superseded:"Путь занят новым выпуском",previous:"Доставлена другая версия",sending:"Отправка выполняется",done:"Выпуск отправлен",partial:"Частично доставлено",
   failed:"Ошибка доставки",unknown:"Требуется проверка результата",manual:"Вручную",paused:"Пауза"}
 const tg=[],disk=[]
 for(const item of items){
   const chat=item.kind==="tg",i=chat?tg.length:disk.length
   const target=chat?data.labels[i]||"Telegram · получатель "+(i+1):folderNames(data.paths,i)
   const mode=chat?((c.routes[i].sendAs??c.sendAs)?"Файл PNG без сжатия":"Фото с предпросмотром"):
      item.format==="16x9"?"Слайд 16:9":"Афиша 1:1"
   const box=el("span",target,"delivery-row")
   const label={waiting:"Ожидает отправки",sending:"Отправляется…",failed:"Ошибка доставки",
      superseded:"Выберите другой путь на Диске",previous:"Доставлена другая версия",unknown:"Проверьте результат",done:chat?"✓ Отправлено":item.verified?"✓ Проверено на Диске":"✓ Загружено"}[item.status]
   box.append(el("small",mode),el("small",label+((item.status==="done"||item.status==="previous")&&item.time?" в "+item.time:""),"receipt "+item.status))
   ;(chat?tg:disk).push(box)
 }
 $("tgName").replaceChildren(...tg)
 $("diskName").replaceChildren(...disk)
 text("diskMode","")
 text("status",title[phase])
 const failed=items.some(item=>item.status==="failed")
 const automatic=phase==="sending"||phase==="preparing"
 const problem=failed||phase==="unknown"||phase==="superseded"
 const retryKeys=live.manualRetry&&failed?new Set(live.retryKeys):null
 const chatError=data.errors.find((error,i)=>error&&(!retryKeys||retryKeys.has(items[i]?.key)))
 const needsDisk=c.disk&&(!retryKeys||items.some(item=>item.kind==="disk"&&retryKeys.has(item.key)))
 const ready=!data.warning&&!chatError&&!(needsDisk&&data.diskAvailable===false)
 const summary=approved?["Выпуск одобрен",author,approvedAt].filter(Boolean).join(" · ")+". ":""
 const detail=phase==="done"&&live.planned?
   "Отправлено вручную. Плановая публикация "+data.publish+(approved||c.mode?" остаётся в расписании.":" ждёт одобрения."):
   phase==="scheduled"?"Публикация "+data.publish:
   phase==="preparing"?"Ожидаем ближайшего запуска планировщика.":
   phase==="approval"&&live.planned&&live.requiresRepeat?"Ручная доставка уже была. Одобрение запустит оставшуюся плановую отправку.":
   phase==="approval"&&live.due<=0?"После одобрения выпуск уйдёт при ближайшем запуске планировщика.":
   phase==="superseded"?"В этой папке уже есть более новый выпуск. Выберите другой путь для файла.":
   phase==="unknown"?"Проверьте результат в чате. Повтор для этого получателя заблокирован.":title[phase]
 notice(data.warning||chatError||(!ready?"Проверьте подключение Диска.":summary+detail),problem||!ready)
 dismissRepeat.hidden=true
 if(data.pendingRepeat){
   if(items.length&&items.every(item=>item.status==="done"&&item.receiptRevision>data.pendingRepeat.revision)){
     clearRepeat(data)
   }else if(phase==="done"){
     text("status","Повтор не подтверждён")
     notice(data.pendingRepeat.message,true)
     dismissRepeat.hidden=false
   }
 }
 data.approved=approved
 data.retry=live.manualRetry&&failed
 data.repeat=!data.retry&&(live.requiresRepeat??(phase==="done"||phase==="previous"))
 const needsApproval=phase==="approval"||live.planned&&!approved&&!c.mode
 $("approve").hidden=automatic||live.manualRetry&&failed||c.paused||c.freq===2||!failed&&!needsApproval
 $("approve").disabled=!ready||$("approve").hidden
 text("approve",failed?"Повторить неудачные":"Одобрить выпуск")
 $("now").disabled=!ready||automatic||data.retryView||problem&&!data.retry
 text("now",data.repeat?"Отправить повторно":data.retry?"Повторить неудачные отправки":"Отправить сейчас")
 text("reset","Обновить выпуск")
 $("retryWindow").disabled=false
 $("ok").disabled=false
 if($("confirm").open&&action!=="configure"&&(
    (action==="approve"?$("approve"):$("now")).disabled||
    action==="again"&&!data.retry||action==="now"&&(data.retry||data.repeat!==confirmedRepeat)
 ))$("confirm").close()
}
function applyDelivery(data,live){
 if(live.changed){
   if(dirty){
     if($("confirm").open)$("confirm").close()
     conflict(Error("Настройки или содержание выпуска изменились. Обновите предпросмотр"))
   }else{
     if($("confirm").open)$("confirm").close()
     lock()
     text("status","Выпуск изменился")
     notice("Изменились настройки, даты или содержание. Обновите предпросмотр.",true)
     text("reset","Обновить выпуск")
   }
   return
 }
 const changed=live.revision!==data.revision
 data.delivery=live
 data.revision=live.revision
 if(changed){data.history=live.history;historyRows(live.history)}
 if(!dirty&&data===current){
   displayDelivery(data,live)
 }
 const fast=["preparing","sending"].includes(live.phase)||(live.phase==="scheduled"||live.planned)&&live.due<60
 scheduleStatus(fast?4000:live.phase==="scheduled"||live.planned?45000:live.phase==="done"?120000:15000)
}
async function syncDelivery(){
 const data=dirty?stored:current
 if(!data?.delivery||!host.isConnected||document.hidden||!$("reading").hidden)return false
 stopTracking()
 const controller=deliveryRequest=new AbortController()
 const timeout=setTimeout(()=>controller.abort(),10000)
 try{
   const status=await api("delivery",{settingsRevision:data.delivery.settingsRevision,
     start:data.start,at:data.at,retryView:data.retryView,stamp:data.stamp,fingerprint:data.fingerprint},
     undefined,undefined,undefined,controller.signal)
   if(deliveryRequest!==controller||!host.isConnected||data!==(dirty?stored:current))return false
   applyDelivery(data,status)
   return true
 }catch(e){
   if(deliveryRequest!==controller)return false
   if(!dirty||e.status===403){
     lock()
     notice(e.status===403?"Нет доступа к выпуску.":"Проверяем состояние доставки. Не повторяйте отправку.",true)
   }
   if(e.status!==403)scheduleStatus(8000)
   return false
 }finally{
   clearTimeout(timeout)
   if(deliveryRequest===controller)deliveryRequest=null
 }
}
function resumeTracking(){
 if(document.hidden||!host.isConnected)stopReading();else if(!$('reading').hidden)refreshReading()
 if(document.hidden||!host.isConnected)stopTracking()
 else if(!busy)syncDelivery()
}
document.addEventListener("visibilitychange",resumeTracking)
window.addEventListener("online",resumeTracking)
window.addEventListener("pageshow",resumeTracking)
window.addEventListener("pagehide",stopTracking)
const detach=new MutationObserver(()=>{
 if(host.isConnected)return
 stopReading()
 stopTracking()
 document.removeEventListener("visibilitychange",resumeTracking)
 window.removeEventListener("online",resumeTracking)
 window.removeEventListener("pageshow",resumeTracking)
 window.removeEventListener("pagehide",stopTracking)
 detach.disconnect()
})
detach.observe(document.body,{childList:true,subtree:true})

async function show(data,message){
 stopTracking()
 const seq=sequence
 lock()
 if(!data.warning&&(!decoded||!data.imageKey||data.imageKey!==decodedKey)){
   text("updating","Обновляем…")
   $("updating").hidden=false
   try{
     const pair=await decodePair(data)
     if(seq!==sequence)return
     decoded=pair;decodedKey=data.imageKey
     art()
   }catch{
     if(seq!==sequence)return
     data.warning="Не удалось показать афишу. Обновите выпуск."
     delete data.images
   }
 }
 current=data
 dismissRepeat.hidden=true
 if(data.delivery&&!dirty&&!data.pendingRepeat){
   const revision=repeatStorage(data)
   if(revision!==undefined)data.pendingRepeat={revision,message:"Результат повтора не подтверждён. Проверьте историю."}
 }
 $("diskWarning").hidden=!data.config.disk||data.diskAvailable!==false
 const c=data.config,manual=c.freq===2
 calendar(data)
 $("updating").hidden=true
 if(data.warning&&$("art").childElementCount){
   $("updating").hidden=false
   text("updating","Показан предыдущий вариант. "+data.warning)
 }
 previewPaths(c,dateOf(data.start))
 const labels=data.labels.map((label,i)=>(label||c.routes[i].cid+" · не подтверждён")+" · "+
   ((c.routes[i].sendAs??c.sendAs)?"Файл PNG без сжатия":"Фото с предпросмотром"))
 deliveryState(c,data.errors.find(Boolean),c.disk&&data.diskAvailable===false?"Диск не подключён":"")
 ;[...$("routes").children].forEach((row,i)=>row.report(data.labels[i],data.errors[i]))
 for(const k of ["reviewChannel","tgName"])text(k,labels.join("\n"))
 for(const k of ["reviewFolder","diskName"])text(k,folderNames(data.paths))
 for(const k of ["reviewFormat","diskMode"])text(k,val("formats"))
 $("targetPaths").hidden=!c.disk
 text("targetFiles",data.paths.join("\n\n"))
 for(const k of ["summary","reviewText","cap"])caption($(k))
 $("tgTarget").hidden=$("reviewTg").hidden=$("summary").hidden=!c.tg
 $("diskTarget").hidden=$("reviewDisk").hidden=!c.disk
 text("paths",data.paths.join("\n\n"));text("reviewFiles",data.paths.join("\n\n"))
 text("reviewPeriod",data.period||"")
 historyRows(data.history||data.log.map(text=>({text})))
 const error=data.warning||data.errors.find(Boolean)
 const disconnected=c.disk&&data.diskAvailable===false
 const ready=!disconnected&&!error&&!dirty&&!data.legacy
 const retry=data.failed||data.rejected
 text("status",dirty?"Черновик":c.paused?"Пауза":manual?"Вручную":retry?"Частично":data.approved||c.mode?"Запланирован":"Ждёт одобрения")
 $("save").onclick=saveSettings
 text("save","Сохранить настройки")
 $("save").disabled=busy||(!dirty&&!data.legacy)||!!error&&!c.paused
 $("retryWindow").hidden=dirty||!data.retryStart
 $("retryWindow").disabled=busy||dirty
 if(data.retryStart)text("retryWindow",data.retryView?"Вернуться к следующему выпуску":"Неудачные отправки · выпуск с "+fmt(dateOf(data.retryStart)))
 $("approve").hidden=manual||c.paused||!retry&&(c.mode||data.approved)
 $("approve").disabled=busy||!ready
 text("approve",retry?"Повторить неудачные":"Одобрить выпуск")
 $("now").disabled=busy||data.retryView||!ready||data.uncertain&&!data.retry
 text("now",data.retry?"Повторить неудачные отправки":"Отправить сейчас")
 $("ok").disabled=busy
 notice(error||(disconnected&&!dirty&&!message?"Яндекс Диск не подключён. Для отправки только в Telegram снимите отметку Диска.":dirty?"Есть несохранённые изменения.":data.legacy?"Сохраните настройки, чтобы использовать новые действия.":
   data.uncertain?"Результат неизвестен. Проверьте чат.":data.retry||retry?"Часть получателей не получила афишу.":message||
   (c.paused?"Выпуск приостановлен.":manual?"Отправка только по вашей команде.":data.approved&&data.approvalAuthor?"Одобрено · "+data.approvalAuthor:data.approved||c.mode?"Выпуск запланирован.":"Для отправки нужно одобрение.")),!!error)
 if(data.delivery&&!dirty)applyDelivery(data,data.delivery)
 else if(dirty)scheduleStatus(15000)
}
function change(){
 if(busy)return
 dirty=true
 clearTimeout(timer)
 const seq=++sequence,c=config()
 lock()
 text("status","Черновик")
 notice("Есть несохранённые изменения.")
 text("updating","Обновляем…")
 $("diskWarning").hidden=!c.disk||stored.diskAvailable!==false
 const dates=localDates(c)
 $("updating").hidden=c.count===current.config.count&&dates.start===current.start
 calendar(dates)
 previewPaths(c,dateOf(dates.start))
 for(const k of ["cap","summary"])caption($(k))
 for(const row of $("routes").children)row.report("","")
 timer=setTimeout(async()=>{
   try{
     if(c.disk&&c.folders.includes(""))throw Error("Папка № "+(c.folders.indexOf("")+1)+". Укажите полный путь или удалите папку.")
     const data=await api("draft",{revision:stored.revision,config:c,imageKey:current.images?current.imageKey:null})
     if(seq!==sequence)return
     if(!data.images&&data.imageKey&&data.imageKey===current.imageKey)data.images=current.images
     await show(data)
   }catch(e){
     if(seq!==sequence)return
     $("updating").hidden=true
     text("status","Черновик")
     if(e.field==="conflict")return conflict(e)
     notice(e.message,true)
     const telegram=e.field==="cid"||/тем[уаы]|чат|Telegram|получател/i.test(e.message)
     const disk=c.disk&&!telegram&&/папк|пут[ьи]|диск|имя файла|расширением \.png/i.test(e.message)
     deliveryState(c,telegram?e.message:"",disk?e.message:"")
     if(e.field==="cid")for(const row of $("routes").children)if(!/^-[1-9]\d*$/.test(row.read().cid))row.report("",e.message)
   }
 },350)
}
function conflict(error){
 notice(error.message+". Ваш черновик сохранён в форме.",true)
 text("save","Проверить мой вариант")
 $("save").disabled=false
 $("save").onclick=async()=>{
   if(!confirm("Проверить ваш черновик поверх новых настроек? При последующем сохранении он заменит все настройки. Чтобы принять изменения другого администратора, отмените свой черновик."))return
   const seq=sequence
   lock()
   try{
     const fresh=await loadSettings(seq)
     if(seq!==sequence)return
     stored=fresh
     change()
   }catch(e){if(seq===sequence)conflict(e)}
 }
}
async function loadSettings(seq=sequence){
 for(let attempt=0;attempt<300;attempt++){
   if(seq!==sequence)throw Error("Черновик изменился.")
   try{return await api("settings")}
   catch(e){
     if(seq!==sequence||e.field!=="dispatch")throw e
     notice(e.message)
     await new Promise(resolve=>setTimeout(resolve,1500))
     if(!host.isConnected)throw e
   }
 }
 throw Error("Доставка ещё не подтверждена. Проверьте историю позже.")
}
async function load(message,seq=sequence){
 const data=await loadSettings(seq)
 if(seq!==sequence)return
 stored=data
 const c=data.config
 for(const k of indexed)$(k).selectedIndex=c[k]
 for(const k of ["time","lead","count","file"])$(k).value=c[k]
 for(const k of ["tg","disk","paused"])$(k).checked=c[k]
 savedCaption=fromRuns(c.rich)
 $("routes").replaceChildren();$("folders").replaceChildren()
 c.routes.forEach(addChat);c.folders.forEach(addFolder)
 if(!c.routes.length)addChat()
 if(!c.folders.length)addFolder()
 dirty=false;busy=false
 await show(data,message)
}
let action,confirmedRepeat,confirmedRevision
function confirmAction(next){
 confirmedRepeat=current.repeat
 confirmedRevision=current.revision
 action=next
 const direct=next==="now"||next==="again"
 $("catchup").hidden=next!=="configure"||!current.askPreview
 $("catchChoice").selectedIndex=current.stalePreview?1:0
 text("catchInfo",current.prepare+" · "+val("owner")+(current.stalePreview?
   " · Выпуск изменился. Старая кнопка одобрения перестанет работать. Чтобы одобрить в Telegram, запросите новый предпросмотр.":
   current.repeatPreview?" · При сохранении без изменений прежняя кнопка или одобрение сохранятся.":""))
 text("confirmTitle",next==="configure"?(current.config.mode?"Включить автоматическую отправку?":"Сохранить настройки?"):next==="again"?"Повторить неудачные отправки?":
   direct?(current.repeat?"Отправить выпуск ещё раз всем получателям?":"Отправить афишу сейчас?"):
   current.delivery?.planned&&current.delivery.requiresRepeat&&!current.retryView?"Одобрить плановую отправку после ручной?":current.retryView?"Повторить неудачные отправки?":"Одобрить выпуск?")
 text("reviewTime",direct?"Сейчас":current.retryView||current.delivery?.due<=0&&next==="approve"?"При ближайшей проверке":current.publish)
 $("choice").hidden=next!=="now"||!current.canSkip
 $("choice").firstChild.textContent="Что сделать с отправкой "+current.publish+"?"
 $("skip").selectedIndex=0
 text("ok",direct?(current.repeat?"Подтвердить повтор":"Отправить сейчас"):next==="configure"?"Сохранить настройки":"Одобрить")
 $("reviewPaths").open=false
 $("confirm").showModal();$("details").scrollTop=0
}
async function sendAndTrack(command,body){
 const operation=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('')
 let result
 try{result=await api("dispatch",{...body,command,operation})}
 catch(e){if(e.status<500)throw e;result={outcome:"running"}}
 for(let i=0;result.outcome==="running"&&i<300;i++){
   notice("Проверяем доставку. Повторно отправлять не нужно.")
   await new Promise(resolve=>setTimeout(resolve,1500))
   if(!host.isConnected)return
   if(current.delivery&&i%3===0)await syncDelivery()
   try{result=await api("progress",{operation})}catch(e){if(e.status<500)throw e;continue}
 }
 if(result.outcome==="stale_repeat")return "stale_repeat"
 if(result.outcome==="partial")return "Часть отправок не подтверждена. Проверьте историю."
 if(result.outcome!=="done")throw Error("Результат не подтверждён. Не отправляйте повторно. Проверьте историю.")
 return "Доставка завершена. Результаты в истории выпуска."
}
async function submit(next){
 if(busy)return
 stopTracking()
 busy=true;lock()
 $("confirm").close()
 root.querySelector(".grid").inert=true
 notice("Выполняем…")
 try{
   const payload={config:current.config,revision:current.revision,fingerprint:current.fingerprint,
     sendPreview:next==="configure"&&current.askPreview&&$("catchChoice").selectedIndex===1,
     automatic:next==="configure",confirm:next==="now",repeat:!!current.repeat,skip:next==="now"&&$("skip").selectedIndex===1}
   if(next==="approve"&&current.retryView)payload.retryStart=current.retryStart
   if(next==="now"||next==="again"){
     if(current.delivery)Object.assign(payload,{revision:confirmedRevision,start:current.start,at:current.at,
       settingsRevision:current.delivery.settingsRevision,stamp:current.stamp})
     const outcome=await sendAndTrack(next,payload)
     if(!outcome)return
     if(outcome==="stale_repeat"){
       await syncDelivery()
       notice("Повтор не выполнен. Сверьте получателей и подтвердите повтор заново.",true)
       return
     }
     clearRepeat(current)
     if(current.delivery){await syncDelivery();return}
     try{await load(outcome)}catch{notice(outcome+" Обновите страницу для просмотра истории.");text("reset","Обновить выпуск")}
     return
   }
   await api(next,payload)
   if(next==="approve"&&current.delivery&&!current.retryView){
     notice("Выпуск одобрен. Проверяем доставку…")
     await syncDelivery()
     return
   }
   await load(next==="configure"?"Настройки сохранены · "+new Date().toLocaleTimeString("ru-RU",
     {hour:"2-digit",minute:"2-digit",timeZone:"Europe/Moscow"})+" мск":next==="approve"?"Выпуск одобрен.":"Результаты отправки в истории выпуска.")
 }catch(e){
   if(next!=="configure"&&current.delivery){
     const wasApproved=current.delivery.approved
     const previous=current.revision
     const message=e.message+" Проверьте результат перед повтором."
     if(next==="now"&&confirmedRepeat&&current.delivery){
       current.pendingRepeat={revision:confirmedRevision,message}
       repeatStorage(current,confirmedRevision)
     }
     if(await syncDelivery()&&!$("status").textContent.includes("изменился")){
       // An earlier manual delivery says nothing about approval of the scheduled release.
       if(next==="approve"){
         if(wasApproved||!current.delivery.approved)notice(message,true)
       }else if(current.revision===previous&&!["done","sending","preparing"].includes(current.delivery.phase)){
         notice(message,true)
       }
     }
     return
   }
   if(e.field==="conflict")return conflict(e)
   if(next==="configure"){
     notice(e.message+" Проверьте настройки ещё раз.",true)
     text("save","Проверить ещё раз")
     $("save").disabled=false
     $("save").onclick=()=>{$("save").onclick=saveSettings;change()}
   }else notice(e.message+" Обновите выпуск перед повтором.",true)
   text("reset","Обновить выпуск")
 }finally{busy=false;root.querySelector(".grid").inert=false}
}
const saveSettings=()=>(current.config.mode||current.askPreview)&&!current.config.paused&&current.config.freq!==2?confirmAction("configure"):submit("configure")
$("save").onclick=saveSettings
$("now").onclick=()=>confirmAction(current.retry?"again":"now")
$("retryWindow").onclick=async()=>{
 if(busy||dirty)return
 const seq=++sequence
 lock()
 try{
   if(current.retryView)return await load(undefined,seq)
   const data=await api("draft",{revision:current.revision,config:current.config,retryStart:current.retryStart})
   if(seq===sequence)await show(data)
 }catch(e){if(seq===sequence){await show(current);notice(e.message,true)}}
}
$("approve").onclick=()=>confirmAction("approve")
$("cancel").onclick=()=>$("confirm").close()
$("ok").onclick=()=>submit(action)
$("reset").onclick=()=>{if(!dirty||confirm("Отменить несохранённые изменения и обновить выпуск?"))location.reload()}
$("addChat").onclick=()=>{addChat();change()}
$("folderHelp").onclick=()=>{
 const hint=$("folderHint")
 hint.hidden=!hint.hidden
 $("folderHelp").setAttribute("aria-expanded",String(!hint.hidden))
}
$("addFolder").onclick=()=>{addFolder("");$("folders").lastChild.querySelector("textarea").focus();change()}
for(const [i,button] of [...$("tabs").children].entries())button.onclick=()=>{
 for(const b of $("tabs").children)b.classList.toggle("active",b===button)
 root.querySelectorAll(".panel").forEach((panel,j)=>panel.hidden=i!==j)
 const grid=root.querySelector(".grid")
 grid.style.scrollMarginTop=($("tabs").offsetHeight+12)+"px"
 grid.scrollIntoView({block:"start",behavior:"instant",container:"nearest"})
}
for(const button of [$("wide"),$("square")])button.onclick=()=>{
 wide=button===$("wide")
 $("wide").classList.toggle("active",wide);$("square").classList.toggle("active",!wide)
 art()
}
root.querySelector(".grid").addEventListener("input",e=>{
 if(e.target!==$("upload")&&stored)change()
})
root.querySelector(".grid").inert=true
try{await load()}catch(e){notice(e.message,true)}
finally{root.querySelector(".grid").inert=false}
}

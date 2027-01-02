"use strict";

// Optional browser smoke test. Run with CHROME=/path/to/chrome node tests/mini_app_browser.js.
// Only the UI assets are served on loopback. Every API call uses synthetic data in the parent frame.
const {spawn} = require("node:child_process");
const {mkdirSync, mkdtempSync, readFileSync, rmSync} = require("node:fs");
const {createServer} = require("node:http");
const {join, resolve} = require("node:path");
const {once} = require("node:events");
const chrome = process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";

async function smoke(visual) {
  const calls = [];
  const schedules = new Map();
  const services = ["left", "right"].map(id => ({id, name:"Кухня", enabled:true}));
  const months = ["2026-12", "2027-01", "2027-02"];
  const tasks = ["101", "202"].map(key => ({key, name:"Смена", enabled:true, people_needed:1,
    people_max:2, show_schedule_label:true, difficulty:1, day_offset:null, requires_any:[], count:2, rules:[]}));
  const members = [71, 72].map(membership_id => ({local_name:"Анна", username:"test" + membership_id, entries:[
    {membership_id, id:"right", local_name:"Анна", tasks:["Смена"], schedule:"approved", dates:[],
      day_offset:null, month_min:0, month_max:2, notifications:true},
  ]}));
  let failRefresh = false, compareVersions = false, poll = null, serial = 0, pending, draft, archive;
  const marker = "Пример " + "текст".repeat(30);
  let readingStage="scheduled", readingSends=0, readingSerial=0, holdPreview, holdRetry, newerReading, failReadingPoll=false;
  function fixture(endpoint, request) {
    if (endpoint.startsWith("posters?action=reading")) {
      const config=JSON.parse(request.body||'{}').config||{root:'/TEST/ПЛАН ЧТЕНИЯ/2027/png',tg:'-100123456789',max:'',day:6,time:'18:00',enabled:false,photos:false,
        rich:[{text:'План чтения · {период}',marks:'',url:''}]};
      const expected={scheduled:'reading-send',failed:'reading-retry',pending:'reading-resolve'}[readingStage];
      if(/reading-(send|retry|resolve)$/.test(endpoint)){
        const body=JSON.parse(request.body);
        if(!expected||!endpoint.endsWith(expected)||body.confirm!==true||body.week!=='2027-01-04'||
           body.revision!==1||body.serial!==readingSerial||JSON.stringify(body.routes)!=='["tg"]')
          throw Error('invalid reading confirmation');
        if(expected==='reading-resolve'){
          if(body.dest!=='tg'||body.received!==0)throw Error('invalid reconciliation');
          readingStage='failed';
        }else readingStage=++readingSends===1?'pending':'sent';
        readingSerial++;
      }
      const action={scheduled:'reading-send',failed:'reading-retry'}[readingStage];
      const release={week:'2027-01-04',serial:readingSerial,busy:readingStage==='sending',phase:readingStage,action,
        files:{'Светлый.png':'✓','Тёмный.png':'✓','Облака.png':'✓'},history:[],
        rows:[{dest:'tg',channel:'Telegram',recipient:config.tg,state:readingStage,label:readingStage}]};
      return {config,release,revision:1,period:'4–10 января 2027',folder:config.root+'/02 нед 04.01-10.01',due:'03.01.2027 · 18:00 мск',
        images:endpoint.endsWith('preview')?Array(3).fill(fixture("posters?action=settings").images.tg):undefined};
    }
    if (endpoint === "posters?action=settings") return {
      images:{slide:"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
              tg:"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="},
      moscow:"2027-01-01T19:00",savedDatesByLead:{24:"2027-01-01"},date:"2027-01-01",canSkip:true,standard:"/Служение",choices:[],labels:[],errors:[],fingerprint:"a",
      config:{weeks:1,routes:[],folders:["/Служение"],rich:[{text:"{период}",marks:"",url:""}],freq:0,count:5,day:4,time:"18:00",lead:24,owner:0,mode:0,paused:false,tg:false,cid:"",
        sendAs:0,caption:"{период}",disk:true,formats:0,folder:"Служение",file:"Собрание.png"},
      log:[],history:[{event:"Загружено на Диск",time:"31.12.2026 · 17:39:05 мск",author:"Анна",text:"Копия"},
        {text:"Запись без времени"}],revision:1,period:"10 января — 7 февраля",start:"2027-01-10",publish:"08.01.2027 · 18:00 мск",
      prepare:"07.01.2027 · 18:00 мск",paths:["/График/Служение/Собрание.png"]};
    if (endpoint === "directory") return {services, months, journal:false, posters:true};
    const {service, month, payload} = JSON.parse(request.body);
    const {action} = payload;
    calls.push({endpoint, service, month, ...payload});
    if (endpoint === "team-api") {
      if (action === "directory") return {services:{left:"Кухня", right:"Кухня"}, enabled:["left","right"], members};
      if (action === "load") return {memberships:[{membership_id:payload.membership_id, local_name:"Анна",
        short_name:"", name:"Кухня", day_offset:null, month_min:null, month_max:null, revision:"rev", tasks:[],
        choices:tasks.map(t => ({issue_id:+t.key, name:t.name})), peers:[], peer_id:null, can_exclude:true}],
        other_services:[], additions:[]};
      if (action === "save") return {saved:true};
    }
    if (endpoint === "editor-api" && service === "assembly") {
      const day = month+"-03", role = "Ответственный по ХКЦ";
      const revision=schedules.get(month)?.revision??1;
      if(action!=="load"&&payload.version!=="v"+revision)throw Error("stale assembly version");
      if (action === "suggest") return {operations:[{op:"add",day,task:role,new_person:"A"}]};
      const dates = [day, month+"-10"];
      const {parts,slots} = structuredClone(schedules.get(month) || {
        parts:Object.fromEntries(dates.map(d=>[d,{"Дополнительные служения":[], "Вторая часть":[]}])),
        slots:Object.fromEntries(dates.map(d=>[d,{[role]:[]}]))
      });
      for (const op of payload.operations || []) {
        if (op.op === "programme") parts[op.day][op.task] = op.items;
        if (op.op === "add") slots[op.day][op.task].push(op.new_person);
      }
      if (action === "save") schedules.set(month,{parts,slots,revision:revision+1});
      return {service:{name:"Собрание"}, month, version:"v"+(schedules.get(month)?.revision??1), status:"draft", dates,
        tasks:[{name:role,needed:1,max:1}, {name:"Архив",enabled:false,needed:0,max:1}], people:[{key:"A",name:"Анна",tasks:[role]}],
        programme:parts, guests:[], options:{"Дополнительные служения":["Причастие"],"Вторая часть":[]},
        slots,approved:{},days:{[day]:{[role]:"05.01"}},person_periods:{[day]:{[role]:{A:"05.01"}}},warnings:[],errors:[],issues:[],changes:[],grants:{}};
    }
    if (endpoint === "editor-api") {
      if (action === "load" && compareVersions) {
        const approved = payload.approved_view === true;
        const day = month + (approved ? "-10" : "-03");
        const key = approved ? "2" : "1";
        const roles = ["Проповедь", "Ответственный по ХКЦ"];
        return {service:{name:"Кухня"}, month, version:"v1", status:approved ? "approved" : "draft",
          has_approved:true, read_only:approved, tasks:roles.map(name => ({name, max:1, needed:1})),
          dates:[day], slots:{[day]:{[roles[0]]:[key]}}, approved:{[day]:{}},
          people:[{key:"1",name:"Сергей",tasks:roles},{key:"2",name:"Денис",tasks:roles}], errors:[], warnings:[],
          changes:[], publication:{telegram:"Ещё не отправляли"}, previous_dates:{}, current_dates:{[key]:[day]}};
      }
      if (action === "load") return {service:{name:"Кухня"}, month, version:"v1", status:"approved", has_approved:true, publication_format:"text", publication_heading:"initial",publication_view:{format:"text",show_changes:true,update:"edit",switch:"replace"},
        source:"auto", people:[], dates:[month+"-03"], tasks:[{name:"Смена",needed:1,max:1}], slots:{}, errors:[], warnings:[], publication:{telegram:"Ещё не отправляли"}};
      if (action === "publication_preview") return {telegram:marker, confirmation:"confirm-" + ++serial};
      if (action === "publication_send") return {channels:{telegram:"Отправлено"}};
      if (action === "view_preview") return payload.view.format==="png"
        ? {source:"Пример PNG",caption:"Подпись графика",png:document.createElement("canvas").toDataURL().split(",")[1]}
        : {source:"Пример текста",sample:marker};
      if (action === "settings") return {version:"v1", has_chat:true, view:{format:"text",show_changes:true,update:"edit",switch:"replace"}, texts:[{kind:"pub",title:"Заголовок графика",value:null,default:"График",fields:[],limit:80}], poll:{start_time:"10:00", deadline_time:"20:00",
        duration_days:3, remind_days:1, day_from:0, day_to:0, format:"tasks", month_min:0, month_max:null,
        allocation_priority:1, people:[]}};
    }
    if (endpoint === "app-api") {
      if (action === "calendar") return {saved:true};
      if (action === "info") return {version:"v1",editor_version:"v1",dates:[month+"-03",month+"-10"], tasks, task_builtin:"Задача {task}", default:"Общий", channels:["Telegram"], reminders:[{id:7,task:"Музыка",enabled:false}], duration:3, draft, archive, count:2, poll, can_launch:!poll};
      if (action === "prepare") {
        pending = payload.kind;
        return {preview:marker, nonce:"preview-" + ++serial};
      }
      if (action === "commit") {
        if (pending === "launch") poll = {open:true, deadline:"2027-01-03T17:00:00Z", answered:1};
        if (pending === "archive") {
          draft = false;
          archive = [19553,19552].map(id => ({id, created_at:"2026-12-29T11:00:00Z",
            reason:"Архивирован вручную", actor:"Администратор"}));
        }
        if (pending === "restore") draft = true;
        return {saved:true};
      }
      if (action === "task" || action === "group") return {saved:true};
    }
    throw Error("Unexpected request " + endpoint + " " + action);
  }
  let live,detachRepeat=false,lostRepeat=false,offline=false,polls=0,loads=0,diskAvailable=true;
  let conflictSettings,operation,attempts=0,firstLoad=true,partialBody=true;
  window.mockFetch = async (endpoint, request) => {
    if(live&&endpoint.startsWith("posters?action=")){
      const answer=value=>({ok:true,status:200,json:async()=>structuredClone(value)});
      if(endpoint.endsWith("settings")){
        loads++;
        const info=fixture(endpoint);
        info.config.tg=true;
        info.config.routes=[{cid:"-1001",topic:4,sendAs:1,name:"Дизайн"}];
        return answer({...info,diskAvailable,delivery:live,labels:["Медиа · Дизайн"],at:"2027-01-01",stamp:"v"});
      }
      if(detachRepeat&&endpoint.endsWith("dispatch"))return answer({outcome:"running"});
      if(lostRepeat&&endpoint.endsWith("dispatch"))throw Error("offline");
      if(lostRepeat&&endpoint.endsWith("progress"))return answer({outcome:"unknown"});
      if(endpoint.endsWith("dispatch"))return answer({outcome:"stale_repeat"});
      if(endpoint.endsWith("approve")){
        const body=JSON.parse(request.body);
        if(body.revision!==live.revision||body.fingerprint!==fixture("posters?action=settings").fingerprint)
          throw Error("stale approval");
        if(live.planned)return {ok:false,status:400,json:async()=>({error:"Нет прав в канале"})};
        Object.assign(live,{approved:true,author:"Иван",approvedAt:"20:28:27",phase:"preparing",revision:2});
        throw Error("approval response lost");
      }
      if(endpoint.endsWith("delivery")){
        polls++;
        if(offline)throw Error("Сбой сети");
        return answer(live);
      }
    }
    if(endpoint==="posters?action=settings"&&conflictSettings)
      return {ok:true,status:200,json:async()=>structuredClone(conflictSettings)};
    if(endpoint==="posters?action=reading"&&firstLoad){
      firstLoad=false;
      throw Error("Сбой сети");
    }
    if(endpoint==="posters?action=dispatch"){
      attempts++;
      operation=JSON.parse(request.body).operation;
      throw Error("Сбой сети");
    }
    if(endpoint==="posters?action=progress"){
      if(partialBody){
        partialBody=false;
        return {ok:true,status:200,json:async()=>{throw Error("Обрыв ответа")}};
      }
      const done=operation&&operation===JSON.parse(request.body).operation&&attempts===1;
      return {ok:true,status:200,json:async()=>({outcome:done?"done":"unknown"})};
    }
    if(endpoint==="posters?action=configure")throw Error("Сбой сети");
    if(endpoint==="posters?action=draft"){
      const {config,revision}=JSON.parse(request.body);
      if(!config.time)return {ok:false,status:400,json:async()=>({error:"Проверьте время публикации"})};
      if(config.file==="mine_{начало}.png"){
        if(revision===1){
          conflictSettings={...fixture("posters?action=settings"),revision:2,moscow:"2027-01-10T12:01",
            date:"2027-01-15",savedDatesByLead:{24:"2027-01-15"},start:"2027-01-24"};
          return {ok:false,status:400,json:async()=>({field:"conflict",error:"Настройки изменены"})};
        }
        check(revision===2,"conflict revision");
        return {ok:true,status:200,json:async()=>({...conflictSettings,config,labels:["Музыка"],errors:[""],
          paths:["/Служение/mine_2027-01-24.png","/TEST/Афиша/Прогон-01/2027/01/Копия/mine_2027-01-24.png"]})};
      }
      const rollover=["rollover.png","next_{начало}.png"].includes(config.file)?{
        date:config.day===5?"2027-01-09":"2027-01-08",savedDatesByLead:{24:"2027-01-08"},
        start:"2027-01-17",moscow:"2027-01-03T12:01",
        paths:["/Служение/","/TEST/Афиша/Прогон-01/2027/01/Копия/"].map(dir=>
          dir+config.file.replace("{начало}","2027-01-17"))
      }:{};
      const error=config.sendAs===1?"Бот reminder не может отправлять файлы в эту группу.":"";
      return {ok:true,status:200,json:async()=>({...fixture("posters?action=settings"),...rollover,config,
        errors:[error],labels:[error?"":"Музыка · Супергруппа"]})};
    }
    if (failRefresh && endpoint === "editor-api") return {ok:false,status:503};
    if(endpoint==="posters?action=reading-status"&&failReadingPoll)throw Error('offline');
    const data = fixture(endpoint, request);
    if(endpoint==="posters?action=reading-retry"&&holdRetry==="timeout"){
      await new Promise((_,reject)=>request.signal?.addEventListener("abort",()=>{holdRetry="aborted";reject(Error("timeout"))}));
    }else if(endpoint==="posters?action=reading-retry"&&holdRetry)await holdRetry;
    else if(endpoint==="posters?action=reading-send"||endpoint==="posters?action=reading-retry")
      throw Error('lost response');
    if(endpoint==="posters?action=reading-preview"&&holdPreview)await holdPreview;
    if(endpoint==="posters?action=reading-status"&&newerReading){
      data.revision=newerReading.revision;
      data.release.week=newerReading.week;
      data.period=newerReading.week;
    }
    return {ok:true, status:200, json:async () => structuredClone(data)};
  };
  const frame = document.querySelector("iframe");
  const doc = () => frame.contentDocument;
  const all = selector => [...doc().querySelectorAll(selector)];
  const one = selector => doc().querySelector(selector);
  const count = action => calls.filter(c => c.action === action).length;
  const last = action => calls.findLast(c => c.action === action);
  const check = (ok, message) => {
    if (!ok) throw Error(frame.width + "px " + frame.contentWindow.location.href + " · " + message);
  };
  function layout() {
    check(doc().documentElement.scrollWidth <= +frame.width, "horizontal page overflow");
    for (const node of all("dialog[open], .mini-nav, main, .linkrow, .mini-nav a")) {
      if (node.offsetWidth) check(node.scrollWidth <= node.clientWidth + 1, "overflow " + node.outerHTML.slice(0, 100));
    }
    const scoped = services.find(s => s.id === "assembly")?.scoped;
    check(all(".mini-nav a").length === (scoped ? 2 : 4) && all(".mini-nav [aria-current]").length === 1,
      "navigation " + doc().body.innerText.slice(0, 100));
    check(all(".mini-nav a").every(a => a.offsetHeight >= 44), "small navigation target");
    check(!one("[role=alert]"), "unexpected UI error");
  }
  function click(selector, label, index = 0) {
    const node = all(selector).filter(n => n.textContent.includes(label))[index];
    check(node && node.offsetWidth && !node.disabled, "unavailable " + label);
    node.click();
  }
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  async function press(selector, label, index) {
    click(selector, label, index);
    await settle();
    layout();
  }
  async function navigate(action) {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(Error("Navigation timed out at " + frame.src)), 4000);
      frame.onload = () => { clearTimeout(timer); resolve(); };
      action();
    });
    await settle();
    layout();
  }
  const go = (selector, label, index) => navigate(() => click(selector, label, index));
  const tab = label => go(".mini-nav a", label);
  const more = async label => { await tab("Ещё"); await go("main .linkrow", label); };
  if (visual) {
    frame.width = innerWidth;
    frame.height = innerHeight;
    draft = true;
    archive = [];
    firstLoad = false;
    services.push({id:"assembly",enabled:true,name:"Собрание"});
    const shot = async (name, node) => {
      node?.scrollIntoView({block:"center", behavior:"instant"});
      await doc().fonts.ready;
      await window.capture(name);
    };
    const poster = id => one("#mini-main > div:last-child").shadowRoot.getElementById(id);
    return visual({
      shot, one, go, tab, press, poster, frame, navigate,
      open: path => navigate(() => { frame.src = "/reports/" + path; }),
      retry() {
        readingStage = "failed";
        readingSends = 1;
        holdRetry = "timeout";
      },
      delivered() {
        live = {phase:"done",approved:true,revision:5,settingsRevision:1,due:-10,history:[],
          items:[{kind:"tg",status:"done",time:"20:28:49"},
                 {kind:"disk",format:"16x9",status:"done",time:"20:28:58"}]};
        lostRepeat = true;
      },
      detach() { lostRepeat = false; detachRepeat = true; }
    });
  }
  for (const width of [319, 320, 390, 395, 1280]) {
    frame.width = width;
    poll = null;
    draft = true;
    archive = [];
    calls.length = 0;
    await navigate(() => { frame.src = "/reports/app?page=services"; });
    check(one(".service-card") && all(".mini-hub .linkrow").length === 4, "missing service shortcuts");
    check(calls.every(c => c.action === "info" && c.service === "left"), "service overview must be read only");
    calls.length = 0;
    const rows = all("main .service-row");
    check(rows.length === 1 && rows[0].innerText.includes("№2"), "service labels look identical");
    await go("main .service-row", "Кухня");
    check(one(".service-card").innerText.includes("№2") && !count("load"), "wrong service context");
    await go(".mini-hub .linkrow", "График");
    check(one(".month-picker").value === months[0], "initial month");
    calls.length = 0;
    await navigate(() => {
      const select = one(".month-picker");
      select.value = months[1];
      select.dispatchEvent(new Event("change"));
    });
    check(last("load")?.service === "right" && last("load").month === months[1], "wrong service or month");
    check(one("#formation .mini-form") && one(".month-picker").value === months[1], "schedule header");
    await press("#sheet button.add","+");
    check(one("dialog[open]").innerText.includes("Создать черновик"), "missing draft confirmation");
    await press("#modal .close","×");
    check(!one("dialog[open]") && !count("create"), "close must not create a draft");
    await tab("Команда");
    check(one("#scope").value === "right", "wrong team");
    const names = all("#list button");
    check(names[0].innerText !== names[1].innerText, "namesakes look identical in brief mode");
    await press("#detailed", "Подробно");
    check(all("#list button")[1].innerText.includes("@test72"), "cannot distinguish namesakes in detail");
    await press("#list button", "Анна", 1);
    check(last("load").membership_id === 72 && !one("#card").hidden, "wrong namesake");
    const choices = all(".task-grid input");
    check(choices.length === 2, "duplicate task labels collapsed");
    check(choices[0].parentNode.innerText !== choices[1].parentNode.innerText, "indistinguishable task labels");
    choices[1].click();
    check(one("#card-sheet").open,"member must open as a sheet");
    await press("#back","×");
    await press("#list button","Анна",1);
    check(one("#card-sheet").open && choices[1].isConnected && choices[1].checked, "member edits lost");
    const leave = new MouseEvent("click", {bubbles:true, cancelable:true});
    one(".mini-nav a").dispatchEvent(leave);
    check(leave.defaultPrevented, "navigation discarded the pending selection");
    await press("#save", "Проверить");
    check(count("save") === 0, "saved before confirmation");
    check(one("#summary").innerText.includes("Смена · №2"), "ambiguous task in confirmation");
    await press("#review-close", "×");
    check(count("save") === 0 && !one("#card").hidden, "lost member edits");
    await press("#save", "Проверить");
    await press("#accept", "Сохранить");
    const saved = last("save");
    check(saved.membership_id === 72 && saved.changes[0].membership_id === 72 &&
      String(saved.changes[0].fields.issue_ids) === "202", "wrong membership or task");
    await more("Задачи");
    await press("main .linkrow", "Смена", 1);
    await press("dialog .linkrow","Периодичность");
    await press("dialog .linkrow","Выборочно");
    await press("dialog button","Выключить");
    await press("dialog button","Обозначать");
    one("dialog select").value = "2";
    await press("dialog .linkrow", "Связь");
    await press("dialog .mini-close", "×");
    check(one("dialog select").value === "2" && count("task") === 0, "task form not restored");
    await navigate(() => click("dialog .primary", "Сохранить"));
    check(last("task").frequency==="selected" && !last("task").enabled && last("task").key === "202", "wrong task key");
    await more("Напоминания");
    await press("main .linkrow","Музыка");
    check(one("dialog pre:last-of-type").textContent==="Задача Музыка","wrong existing task preview");
    await press("dialog .mini-close","×");
    await press("main .linkrow", "Добавить напоминание");
    check(one("dialog pre").textContent==="Общий","service template");
    one("dialog select").selectedIndex = 2;
    one("dialog select").dispatchEvent(new Event("change"));
    check(one("dialog pre").textContent==="Задача {task}", "wrong default for new task reminder");
    one("dialog input[type=checkbox]").click();
    const source = all("dialog select").at(-1);
    source.value="own";
    source.dispatchEvent(new Event("change"));
    check(one("dialog textarea").offsetWidth,"custom reminder text hidden");
    one("dialog textarea").value = "Черновик";
    one("dialog textarea").dispatchEvent(new Event("input"));
    await press("dialog .mini-close", "×");
    await press("main .linkrow", "Добавить напоминание");
    check(one("dialog textarea").value === "Черновик" && one("dialog select").selectedIndex === 2, "lost reminder");
    check(one("dialog pre:last-of-type").textContent === "Черновик", "reminder example");
    one("dialog textarea").setSelectionRange(0,8);
    await press("dialog button","Вставить ссылку");
    one('dialog input[type="url"]').value="https://example.org/?a=1&b=2#x";
    await press("dialog button","Применить");
    check(one("dialog .notice-link")?.textContent==="Черновик","missing link in custom preview");
    const edit=one("dialog textarea");
    edit.setSelectionRange(0,0);
    edit.dispatchEvent(new Event("beforeinput"));
    edit.setRangeText("Ч",0,0,"end");
    edit.dispatchEvent(new Event("input"));
    check(one("dialog .notice-link")?.textContent==="Черновик","lost repeated prefix");
    edit.setSelectionRange(0,1);
    edit.dispatchEvent(new Event("beforeinput"));
    edit.setRangeText("",0,1,"end");
    edit.dispatchEvent(new Event("input"));
    await press("dialog .notice-link","Черновик");
    check(one('dialog input[type="url"]').value.endsWith("&b=2#x"),"lost URL parameters");
    await press("dialog button","Отмена");
    await navigate(() => click("dialog .primary", "Сохранить"));
    check(last("group").body.startsWith("[[nbc-link:"),"missing saved link");
    check(last("group").enabled === false && last("group").key === "202", "wrong reminder target");
    await more("Сформировать график");
    await go("main .linkrow","Даты задач");
    await press("#modal .calendar-choice","Смена",1);
    await press("#modal button","Все даты");
    await press("#modal .calendar-choice","10");
    await press("#modal button","Проверить изменения");
    await press("#modal .close","×");
    check(all('#modal [aria-pressed=true]').length===1 && !count("calendar"),"lost date selection");
    await press("#modal button","Проверить изменения");
    await navigate(()=>click("#modal .primary","Сохранить"));
    check(last("calendar").key==="202" && !last("calendar").draft && last("calendar").selected.length===1,"calendar");
    for (const [label, kind] of [["Авто", "calculate"], ["Загрузить", "excel"], ["Запустить", "launch"]]) {
      await press(".method-picker summary","");
      await press("main button", label);
      await press(".formation-submit button","");
      check(last("prepare").kind === kind && one("dialog pre").textContent === marker, "missing " + kind + " preview");
      await press("dialog button", "Закрыть");
      check(count("commit") === 0, "committed cancelled preview");
    }
    await press(".method-picker summary","");
    await press("main button", "Запустить");
    await press(".formation-submit button","Предпросмотр");
    check(count("commit") === 0, "launched without confirmation");
    const nonce = "preview-" + serial;
    await navigate(() => click("dialog .primary", "Отправить"));
    check(count("commit") === 1 && last("commit").nonce === nonce && one(".warn"), "wrong launch confirmation");
    await press(".method-picker summary","");
    await press("main button", "Остановить");
    await press(".formation-submit button","Проверить");
    await press("dialog button", "Закрыть");
    check(count("commit") === 1, "closed without confirmation");
    await go("main .linkrow", "Настройки опроса");
    check(one("dialog[open] .poll-settings"), "poll settings not opened");
    await go("#modal .close", "×");
    check(one(".formation-submit"),"poll close did not return to formation");
    await tab("График");
    await press("footer button", "Подготовить отправку");
    one("#modal textarea").value = "После";
    all("#modal select").at(-1).value = "after";
    await press("#modal button","Обновлён");
    await press("#modal summary", "Как обновлять публикацию");
    const policy = one("#modal select");
    policy.value = "new";
    policy.dispatchEvent(new Event("change"));
    await press("#modal button", "Формат и обновление публикации");
    check(all("#modal select").slice(1).every(s=>s.offsetHeight>=46),"compact menu");
    await press("#modal button","Пример");
    check(one("#modal pre").textContent===marker,"missing sample text");
    await press("#modal .close","×");
    await press("#modal button","Картинка");
    await press("#modal button","Пример");
    for (let i=0;i<50 && !one("#modal canvas");i++) await settle();
    check(one("#modal canvas")?.width===300,"missing sample PNG");
    check(one("#modal .note").textContent==="Подпись графика","missing caption");
    await press("#modal .close","×");
    check(one("#modal select").value==="png","lost image choice");
    await press("#modal button","Текст");
    await press("#modal .close", "×");
    await press("#modal button", "Заголовок и общее сообщение");
    await press("#modal button", "Заголовок графика");
    await press("#modal .close", "×");
    await press("#modal .close", "×");
    await press("#modal .primary", "Предпросмотр");
    await press("#modal .close", "×");
    check(one("#modal textarea").value === "После" && all("#modal select").at(-1).value === "after" && one("#modal select").value === "new", "lost note");
    await press("#modal .primary", "Предпросмотр");
    check(count("publication_send") === 0, "published without confirmation");
    await press("#modal .primary", "Подтвердить отправку");
    check(count("publication_send") === 1 && last("publication_send").extra_after && last("publication_send").heading==="updated" && last("publication_send").view.update==="new" && last("publication_send").confirmation === "confirm-" + serial,
      "publication confirmation mismatch");
    await press("#modal .close", "×");
    await tab("Ещё");
    await press("main button", "Архив черновиков");
    check(one("dialog").innerText.includes("пока нет"), "missing empty archive state");
    await press("dialog button", "Закрыть");
    await press("main button", "Архивировать черновик");
    check(last("prepare").kind === "archive" && !("archive_id" in last("prepare")), "wrong archive request");
    await press("dialog button", "Закрыть");
    check(count("commit") === 1, "archived without confirmation");
    await press("main button", "Архивировать черновик");
    await navigate(() => click("dialog .primary", "Архивировать черновик"));
    check(count("commit") === 2 && last("commit").nonce === "preview-" + serial, "wrong archive preview");
    check(!one("main").innerText.includes("Архивировать черновик"), "retired draft still offered");
    await press("main button", "Архив черновиков");
    const versions = all("dialog .linkrow");
    check(versions.length === 2 && versions[0].innerText !== versions[1].innerText, "ambiguous archive");
    check(!one("dialog").innerText.includes("1955"), "archive ID exposed");
    await press("dialog .linkrow", "Архивирован вручную");
    await press("dialog .mini-close", "×");
    await press("dialog .linkrow", "Архивирован вручную", 1);
    check(last("prepare").kind === "restore" && last("prepare").archive_id === 19552, "wrong archive selection");
    check(count("commit") === 2, "restored without confirmation");
    await navigate(() => click("dialog .primary", "Восстановить черновик"));
    check(count("commit") === 3 && last("commit").nonce === "preview-" + serial &&
      frame.contentWindow.location.pathname.endsWith("/editor"), "wrong restore confirmation");
    compareVersions = true;
    await tab("График");
    check(one(".fill-seats") && one(".long-role") && one("#sheet").innerText.includes("Сергей"), "draft layout");
    await press("#versions button", "Утверждён");
    check(last("load").approved_view && last("load").version === "v1" && one("#buttons").hidden &&
      !one("#sheet .add") && one("#sheet").innerText.includes("Денис"), "approved read-only snapshot");
    await press(".date-toggle", "Даты");
    check(one(".hints").innerText.includes("10.01") && one("#dates").innerText.includes("10.01"), "approved dates");
    failRefresh = true;
    click(".mini-refresh", "");
    await settle();
    failRefresh = false;
    check(one("#dock").hidden && one("#modal[open] [role=alert]")?.offsetWidth, "refresh failure is visible");
    await press("#modal button", "Вернуться");
    await press("#versions button", "Черновик");
    await press(".date-toggle", "Даты");
    check(one(".hints").innerText.includes("03.01") && one("#dates").innerText.includes("03.01"), "draft dates");
    check(!one("#buttons").hidden && one("#sheet .add") && one("#sheet").innerText.includes("Сергей"), "restore draft");
    await press("#settings","");
    await press("#modal button","Публикация");
    one("#modal textarea").value="Оставить";
    await press("#modal .close","×");
    await press("#modal button","Сохранить и выйти");
    const prepared=count("prepare");
    await press("#modal button","Архивировать черновик");
    check(count("prepare")===prepared && one("#modal .settings-grid"),"archive lost suspended settings");
    await press("#modal button","Публикация");
    check(one("#modal textarea").value==="Оставить","lost suspended publication");
    compareVersions = false;
    check(calls.every(c => c.service === "right" && c.month === months[1]), "service/month changed");
    services.push({id:"assembly",enabled:true,name:"Собрание"});
    // 1.3. Enter from another service and follow the actual back link.
    await navigate(()=>{frame.src="/reports/app?page=services&service=left&month=2027-01";});
    await go("main .service-row","Кухня");
    await tab("Ещё");
    check(one("main h1").innerText.includes("Кухня"),"wrong starting service");
    await go("main .linkrow","Афиша");
    const parentLink=one(".mini-parent");
    check(parentLink.innerText.replace(/\s+/g," ").trim()==="‹ Ещё" &&
          !parentLink.querySelector("svg,img") && one("main h1").innerText==="Афиша","poster parent");
    const posterRoot=one("#mini-main > div:last-child").shadowRoot;
    check(posterRoot.querySelector("header").innerText.includes("График «Собрание»"),"poster source");
    await go(".mini-parent","Ещё");
    const returned=new URL(frame.contentWindow.location.href).searchParams;
    check(returned.get("page")==="more" && returned.get("service")==="right" &&
          one("main h1").innerText.includes("Кухня"),"poster return to service");
    await go("main .linkrow","Афиша");
    const poster=one("#mini-main > div:last-child").shadowRoot;
    for(let i=0;i<50&&!poster.getElementById("art").childElementCount;i++)await new Promise(r=>setTimeout(r,20));
    const reading=id=>poster.getElementById(id);
    readingStage='scheduled';readingSends=0;readingSerial=0;
    firstLoad=true;reading('rPlan').click();
    for(let i=0;i<30&&reading('reading').inert;i++)await new Promise(r=>setTimeout(r,20));
    check(reading('rSave').disabled&&reading('rRoot').disabled&&!reading('rRetry').hidden,'reading initial failure');
    reading('rRetry').click();
    for(let i=0;i<30&&!reading('rTiles').childElementCount;i++)await new Promise(r=>setTimeout(r,20));
    check(reading('rTiles').childElementCount===3 && reading('rDay').selectedIndex===6,'reading preview');
    reading('rDay').scrollIntoView({block:'center'});
    reading('rDay').click();
    const dayMenu=reading('choicePopup');
    check(dayMenu?.matches(':popover-open') && dayMenu.children[6].getAttribute('aria-selected')==='true','reading day menu');
    dayMenu.children[6].click();
    reading('rFold').open=true;
    reading('readingCaption').click();
    check(reading('sample').textContent.includes('4–10 января'),'reading caption');
    reading('apply').click();
    reading('rSave').click();
    for(let i=0;i<30&&reading('reading').inert;i++)await new Promise(r=>setTimeout(r,20));
    check(reading('rMessage').textContent.includes('сохранены'),'save reading');
    const settleReading=async phase=>{
      for(let i=0;i<50&&reading('rPhase').textContent!==phase;i++)await new Promise(r=>setTimeout(r,20));
      check(reading('rPhase').textContent===phase,'reading status '+phase);
    };
    check(reading('rChecks').textContent.includes('3 из 3'),'reading files');
    reading('rNow').click();
    check(reading('rConfirm').open&&reading('rDestinations').textContent.includes('Telegram'),'reading confirmation');
    check(getComputedStyle(reading('rReviewCaption')).whiteSpace==='pre-wrap','reading caption line breaks');
    reading('rBack').click();
    check(!readingSends,'reading cancel');
    reading('rTime').value='13:45';
    reading('rTime').dispatchEvent(new Event('input',{bubbles:true}));
    reading('rLog').open=true;
    failReadingPoll=true;
    await reading('rRefresh').onclick();
    check(reading('reading').textContent.includes('Не удалось обновить статус'),'reading poll error');
    failReadingPoll=false;
    readingStage='sending';
    reading('rRefresh').click();
    await settleReading('sending');
    check(!reading('reading').textContent.includes('Не удалось обновить статус')
          &&reading('rMessage').textContent.includes('не сохранены'),'poll recovery preserves edits');
    check(reading('rTime').value==='13:45'&&reading('rLog').open&&reading('rSave').disabled,'preserve reading changes');
    reading('rTime').value='18:00';
    reading('rTime').dispatchEvent(new Event('input',{bubbles:true}));
    readingStage='scheduled';
    frame.contentWindow.dispatchEvent(new Event('online'));
    await settleReading('scheduled');
    reading('rNow').click();
    reading('rOK').click();reading('rOK').click();
    await settleReading('pending');
    check(reading('reading').textContent.includes('Не отправляйте повторно'),'pending caution');
    check(readingSends===1&&reading('rNow').hidden,'prevent duplicates');
    reading('rRoutes').querySelector('button').click();
    check(reading('rOK').disabled,'pending requires channel check');
    reading('rCount').value='0';reading('rCount').dispatchEvent(new Event('change'));
    reading('rOK').click();
    await settleReading('failed');
    check(readingSends===1&&reading('rNow').textContent.includes('Повторить'),'separate reading retry');
    reading('rNow').click();
    if(width===395){
      let release;
      holdRetry=new Promise(resolve=>{release=resolve});
      const command=reading('rOK').onclick();
      newerReading={revision:2,week:'2027-01-04'};
      await reading('rRefresh').onclick();
      failReadingPoll=true;
      release();
      await command;
      check(reading('rSave').disabled&&reading('rRelease').textContent===newerReading.week,'late command after newer settings');
      failReadingPoll=false;
      holdRetry=newerReading=null;
    }else if(width===320){
      holdRetry="timeout";
      const win=frame.contentWindow, original=win.setTimeout;
      win.setTimeout=(fn,ms,...args)=>original(fn,ms===45000?20:ms,...args);
      try{
        await reading('rOK').onclick();
        check(holdRetry==="aborted","command request aborted");
      }finally{win.setTimeout=original;holdRetry=null}
      check(!reading('rSave').disabled&&!reading('checkReading').disabled,'timeout unlocks controls');
    }else reading('rOK').click();
    await settleReading('sent');
    check(!reading('reading').textContent.includes('Не отправляйте повторно'),'confirmed send clears caution');
    check(readingSends===2&&reading('rNow').hidden,'confirmed reading delivery');
    if(width===390){
      for(const revision of [1,2]){
        let release;
        holdPreview=new Promise(resolve=>{release=resolve});
        reading('checkReading').click();
        newerReading={revision,week:revision===1?'2027-01-11':'2027-01-04'};
        await reading('rRefresh').onclick();
        release();
        for(let i=0;i<50&&reading('checkReading').disabled;i++)await new Promise(r=>setTimeout(r,20));
        check(reading('rRelease').textContent===newerReading.week&&!reading('rTiles').childElementCount,
              'stale reading preview');
        if(revision===2)check(reading('rSave').disabled,'stale reading settings');
        holdPreview=newerReading=null;
      }
    }
    reading('rSchedule').click();
    check(poster.querySelector("#art img")?.naturalWidth,"artwork unavailable");
    check(poster.getElementById("log").textContent.includes("Загружено на Диск · 31.12.2026 · 17:39:05 мск · Анна") &&
          poster.getElementById("log").lastChild.textContent==="Запись без времени","delivery time and legacy history");
    check(poster.getElementById("interval").textContent.includes("пятницам"),"poster weekly schedule");
    poster.getElementById("approve").click();
    check(poster.getElementById("confirm").open && poster.getElementById("reviewFiles").textContent.includes("Служение"),"poster confirmation");
    poster.getElementById("cancel").click();
    if(width===390){
      const field=id=>poster.getElementById(id);
      field("tabs").children[2].click();
      check(field("examples").textContent.includes("1 января → 10 января"),"poster start");
      field("now").click();
      check(!field("choice").hidden && field("confirm").open,"skip option missing");
      field("skip").click();
      const popup=field("choicePopup");
      check(popup?.matches(":popover-open")&&getComputedStyle(popup).display==="grid","dialog menu style");
      popup.children[0].click();
      field("ok").click();
      for(let i=0;i<200&&!field("notice").textContent.includes("Доставка завершена");i++)
        await new Promise(resolve=>setTimeout(resolve,20));
      check(field("notice").textContent.includes("Доставка завершена"),"manual dispatch lost response");
      field("tg").click();
      const cid=field("routes").querySelector("input"), info=field("routes").querySelector("output");
      cid.value="-1001234567890";
      const changed=node=>node.dispatchEvent(new Event("input",{bubbles:true}));
      field("time").value="";changed(field("time"));
      await new Promise(resolve=>setTimeout(resolve,600));
      check(field("notice").textContent.includes("время публикации")&&
            !field("diskState").classList.contains("error"),"schedule error attributed to Disk");
      field("time").value="18:00";changed(field("time"));
      field("freq").selectedIndex=1;changed(field("freq"));
      check(field("examples").textContent.startsWith("15 января → 24 января"),"instant fortnight");
      field("freq").selectedIndex=2;changed(field("freq"));
      check(field("publish").textContent==="Вручную","instant manual");
      field("freq").selectedIndex=0;changed(field("freq"));
      field("first").value="0";changed(field("first"));
      check(field("period").textContent.startsWith("3 января"),"instant Sunday");
      field("first").value="1";changed(field("first"));
      changed(cid);
      await new Promise(resolve=>setTimeout(resolve,650));
      check(info.textContent==="Музыка · Супергруппа" && !field("save").disabled &&
            field("approve").disabled,"group recipient missing");
      field("save").click();
      await new Promise(resolve=>setTimeout(resolve,60));
      check(cid.value==="-1001234567890" && cid.getAttribute("aria-invalid")==="false" &&
            field("notice").textContent.includes("Сбой сети"),"lost draft on failure");
      field("routes").querySelector(".sendAs").selectedIndex=1;changed(field("routes").querySelector(".sendAs"));
      await new Promise(resolve=>setTimeout(resolve,650));
      check(info.getClientRects().length>0 && info.textContent.includes("файлы") && field("save").disabled &&
            !field("tgName").textContent.includes("Музыка"),"missing inline permission error");
      field("addFolder").click();
      const folder=field("folders").lastChild.querySelector("textarea");
      folder.value="/TEST/\n Афиша/Прогон-01/{год}/{месяц}/Копия";changed(folder);
      folder.blur();
      check(folder.value==="/TEST/Афиша/Прогон-01/{год}/{месяц}/Копия" &&
        field("paths").textContent.includes("/TEST/Афиша/Прогон-01/2027/01/Копия/"),"wrapped PDF path");
      field("editCaption").click();
      const editor=poster.host.querySelector("#rCaption");
      const chooseText=()=>{
        const selection=doc().getSelection(),range=doc().createRange();
        range.selectNodeContents(editor);selection.removeAllRanges();selection.addRange(range);
      };
      editor.textContent="Программа";chooseText();
      const tool=cmd=>field("rTools").querySelector('[data-c="'+cmd+'"]').click();
      for(const [cmd,tag] of [["bold","b"],["italic","i"],["underline","u"]]){
        tool(cmd);check(field("sample").querySelector(tag),"missing "+cmd);
      }
      tool("removeFormat");
      check(!field("sample").querySelector("b,i,u"),"clear format");
      doc().getSelection().collapseToEnd();
      tool("period");
      check(editor.textContent==="Программа{период}","insert token");
      doc().execCommand("undo");
      check(editor.textContent==="Программа","undo period");
      tool("period");
      check(field("sample").textContent.includes("10 января"),"caption period");
      field("rTools").querySelector('[data-c="link"]').click();
      check(field("rLink").open,"link dialog");
      const original=editor.textContent;
      field("rCancel").click();
      check(!field("rLink").open&&editor.textContent===original,"cancel link");
      chooseText();tool("link");
      field("rUrl").value="https://example.org/program";
      field("rLink").querySelector("form").requestSubmit();
      check(field("sample").querySelector("a")?.href==="https://example.org/program","apply link");
      field("back").click();
      field("routes").querySelector(".sendAs").selectedIndex=0;
      field("day").selectedIndex=5;
      field("file").value="rollover.png";changed(field("file"));
      for(let i=0;i<80&&!field("period").textContent.startsWith("17 января");i++)
        await new Promise(resolve=>setTimeout(resolve,20));
      check(field("period").textContent.startsWith("17 января"),"server rollover");
      field("day").selectedIndex=4;changed(field("day"));
      check(field("examples").textContent.startsWith("8 января → 17 января"),"restore saved Friday after rollover");
      field("file").value="next_{начало}.png";changed(field("file"));
      check(field("period").textContent.startsWith("17 января") &&
            field("paths").textContent.includes("/2027/01/Копия/next_2027-01-17.png"),"stale dates after rollover");
      for(let i=0;i<80&&field("save").disabled;i++)await new Promise(resolve=>setTimeout(resolve,20));
      check(!field("save").disabled&&field("period").textContent.startsWith("17 января") &&
            field("paths").textContent.includes("/2027/01/Копия/next_2027-01-17.png"),"server path after rollover");
      field("file").value="mine_{начало}.png";changed(field("file"));
      for(let i=0;i<80&&field("save").disabled;i++)await new Promise(resolve=>setTimeout(resolve,20));
      check(field("save").textContent==="Проверить мой вариант","conflict prompt");
      const originalConfirm=frame.contentWindow.confirm;
      frame.contentWindow.confirm=()=>true;
      try{await field("save").onclick()}finally{frame.contentWindow.confirm=originalConfirm}
      const freshDraft=()=>field("file").value==="mine_{начало}.png" &&
        field("period").textContent.startsWith("24 января") && field("paths").textContent.includes("mine_2027-01-24.png");
      check(freshDraft(),"conflict calendar baseline");
      for(let i=0;i<80&&field("save").disabled;i++)await new Promise(resolve=>setTimeout(resolve,20));
      check(!field("save").disabled&&field("save").textContent==="Сохранить настройки"&&freshDraft(),"validated draft");
      conflictSettings=undefined;
      live={phase:"approval",approved:false,revision:1,settingsRevision:1,due:-10,history:[],
        items:[{kind:"tg",status:"waiting"},{kind:"disk",format:"16x9",status:"waiting"}]};
      await go(".mini-parent","Ещё");
      await go("main .linkrow","Афиша");
      const ui=id=>one("#mini-main > div:last-child").shadowRoot.getElementById(id);
      const settle=()=>new Promise(resolve=>setTimeout(resolve,30));
      const resume=async()=>{frame.contentWindow.dispatchEvent(new Event("online"));await settle()};
      for(let i=0;i<60&&!ui("tgName").querySelector(".receipt");i++)await settle();
      check(!ui("approve").disabled&&ui("tgName").textContent.includes("PNG"),"live preview");
      Object.assign(live,{phase:"done",planned:true,due:1200});
      for(const item of live.items)item.status="done";
      await resume();
      ui("approve").click();ui("ok").click();await settle();
      check(ui("notice").textContent.includes("Нет прав в канале")&&!ui("approve").disabled,"approval failure after manual send");
      Object.assign(live,{phase:"approval",planned:false,due:-10});
      for(const item of live.items)item.status="waiting";
      await resume();
      ui("approve").click();ui("ok").click();await settle();
      check(ui("approve").hidden&&ui("now").disabled&&ui("notice").textContent.includes("20:28:27"),"approval receipt");
      Object.assign(live,{phase:"sending",revision:3,history:[{text:"Telegram получил файл"}]});
      Object.assign(live.items[0],{status:"done",time:"20:28:49"});
      live.items[1].status="sending";
      await resume();
      check(ui("tgName").textContent.includes("20:28:49")&&ui("diskName").textContent.includes("Отправляется")&&
        !ui("releaseHistory").open&&ui("log").textContent.includes("получил"),"partial progress");
      offline=true;await resume();
      check(ui("now").disabled&&ui("notice").textContent.includes("Не повторяйте"),"offline lock");
      offline=false;live.phase="superseded";live.items[1].status="superseded";await resume();
      check(ui("now").disabled&&ui("notice").textContent.includes("другой путь"),"newer slide protected");
      live.phase="partial";live.revision++;live.items[1].status="failed";await resume();
      check(ui("now").disabled&&ui("approve").textContent.includes("неудачные"),"retry failed only");
      live.manualRetry=true;live.retryKeys=["disk:file"];live.items[1].key="disk:file";await resume();
      check(!ui("now").disabled&&ui("approve").hidden&&ui("now").textContent.includes("неудачные"),"paused retry");
      live.manualRetry=false;
      live.phase="done";live.revision++;Object.assign(live.items[1],{status:"done",time:"20:28:58"});
      await resume();
      check(ui("status").textContent==="Выпуск отправлен"&&ui("diskName").textContent.includes("20:28:58")&&loads===1,"live final");
      ui("now").click();
      check(ui("confirm").open&&ui("confirmTitle").textContent.includes("ещё раз"),"repeat confirmation");
      ui("ok").click();await settle();
      check(ui("notice").textContent.includes("Повтор не выполнен"),"stale repeat shown as done");
      lostRepeat=true;
      ui("now").click();ui("ok").click();
      for(let i=0;i<80&&!ui("notice").textContent.includes("не подтверждён");i++)await settle();
      check(ui("notice").textContent.includes("не подтверждён"),"old receipt masks lost repeat");
      lostRepeat=false;
      const reloadRelease=async()=>{
        await navigate(()=>frame.contentWindow.location.reload());
        for(let i=0;i<60&&!ui("tgName").querySelector(".receipt");i++)await settle();
      };
      await reloadRelease();
      check(ui("status").textContent==="Повтор не подтверждён","reload lost repeat warning");
      ui("now").click();ui("ok").click();await settle();
      check(ui("notice").textContent.includes("Повтор не выполнен"),"stale response after lost request");
      await resume();
      check(ui("status").textContent==="Повтор не подтверждён","stale repeat cleared previous warning");
      detachRepeat=true;
      const view=one("#mini-main > div:last-child"), parent=view.parentNode;
      ui("now").click();ui("ok").click();await settle();
      view.remove();
      await new Promise(resolve=>setTimeout(resolve,1600));
      parent.append(view);detachRepeat=false;
      await reloadRelease();
      check(ui("status").textContent==="Повтор не подтверждён","detached repeat cleared warning");
      live.revision++;
      await resume();
      check(ui("status").textContent==="Повтор не подтверждён","unrelated revision lost repeat warning");
      live.revision++;
      for(const item of live.items)item.receiptRevision=live.revision;
      await resume();
      check(ui("status").textContent==="Выпуск отправлен","fresh receipts did not clear warning");
      await reloadRelease();
      check(ui("status").textContent==="Выпуск отправлен","resolved warning returned after reload");
      lostRepeat=true;
      ui("now").click();ui("ok").click();
      for(let i=0;i<80&&ui("status").textContent!=="Повтор не подтверждён";i++)await settle();
      lostRepeat=false;
      ui("releaseHistory").open=true;
      const dismiss=ui("releaseHistory").querySelector("button");
      check(dismiss&&!dismiss.hidden,"missing repeat dismissal");
      dismiss.click();await reloadRelease();
      check(ui("status").textContent==="Выпуск отправлен","dismissed warning returned");
      ui("rPlan").click();const before=polls;await resume();
      check(polls===before,"hidden schedule still polling");
      ui("rSchedule").click();await settle();
      check(polls===before+1,"resume schedule");
      ui("file").value="my_new_file.png";changed(ui("file"));
      live.revision++;live.history.unshift({text:"Новая запись"});await resume();
      check(ui("file").value==="my_new_file.png"&&ui("log").textContent.includes("Новая запись")&&
            !ui("releaseHistory").open,"dirty delivery refresh");
      live.changed=true;await resume();
      check(ui("file").value==="my_new_file.png"&&ui("save").textContent==="Проверить мой вариант","stale form");
      live.changed=false;diskAvailable=false;
      live.phase="partial";live.manualRetry=true;live.retryKeys=["tg:chat"];
      Object.assign(live.items[0],{key:"tg:chat",status:"failed"});
      await go(".mini-parent","Ещё");
      await go("main .linkrow","Афиша");
      for(let i=0;i<60&&!ui("tgName").querySelector(".receipt");i++)await settle();
      check(!ui("now").disabled&&ui("now").textContent.includes("неудачные"),"unrelated disk blocks retry");
      diskAvailable=true;live=undefined;
    }
    await navigate(()=>{frame.src="/reports/editor?service=assembly&month=2027-01&team=1";});
    await press("#dates button","03.01");
    check(one(".assembly section[aria-current]"),"highlight day");
    await press("#dates button","03.01");
    check(!one(".assembly section[aria-current]"),"unhighlight day");
    await press(".extra-service","Служение");
    one(".programme-item input").click();
    await press("#modal button","Сохранить в черновик");
    check(one(".programme-row").innerText.includes("Причастие"),"communion");
    await press(".task-month","Ответственный по ХКЦ");
    check(one(".focused-task").innerText.includes("05.01"), "actual task date after filter");
    await press("#sheet button","Автоматически");
    await press("#modal button","Применить к черновику");
    check(one("#sheet .suggestion").innerText==="Анна","new assignment");
    await press("#buttons button","Проверить и утвердить");
    check(one("#modal .review-day").innerText.includes("Анна") &&
          one("#modal .review-day").innerText.includes("05.01"), "review with actual date");
    await navigate(()=>frame.contentWindow.location.reload());
    check(one(".programme-row").innerText.includes("Причастие") && one("#sheet").innerText.includes("Анна"), "lost edits");
    const secondDay = all(".assembly section")[1];
    check(secondDay && !secondDay.innerText.includes("Анна") && !secondDay.innerText.includes("Причастие"),
      "first date edits leaked to second date");
    await press(".task-month","Архив");
    check(!one("#sheet").innerText.includes("Автоматически"), "disabled suggestion");
    schedules.clear();
    services.at(-1).scoped = true;
    await navigate(()=>{frame.src="/reports/app?page=more&service=assembly&month=2027-01";});
    check(one("main a").href.includes("editor?service=assembly"), "stale admin link");
    services.pop();
  }
}

async function run() {
  const root = resolve(__dirname, "../bot/report_assets");
  const temp = resolve(__dirname, "../.tmp/tests");
  mkdirSync(temp, {recursive:true});
  const pages = new Map();
  pages.set("/fixture.js", ["application/javascript",
    "window.Telegram={WebApp:{ready(){},expand(){},initData:'auth_date='+Math.floor(Date.now()/1000)}};" +
    "window.fetch=parent.mockFetch;window.confirm=()=>false;"]);
  for (const name of ["app", "team", "editor"]) {
    const page = readFileSync(join(root, name + ".html"), "utf8").replace(
      "https://telegram.org/js/telegram-web-app.js", "/fixture.js");
    pages.set("/reports/" + name, ["text/html", page]);
  }
  for (const name of ["nav", "team", "editor", "poster"]) {
    for (const ext of ["js", "css"]) {
      const file = name + "." + ext;
      pages.set("/reports/" + file, [ext === "js" ? "application/javascript" : "text/css", readFileSync(join(root, file))]);
    }
  }
  pages.set("/", ["text/html", '<!doctype html><iframe height="760"></iframe><script src="/smoke.js"></script>']);
  pages.set("/smoke.js", ["application/javascript", "(" + smoke.toString() +
    ')().then(()=>({}),error=>({error:error.stack})).then(result=>fetch("/done",{method:"POST",body:JSON.stringify(result)}))']);
  let finish;
  const completed = new Promise(resolve => { finish = resolve; });
  const server = createServer((req, res) => {
    const path = req.url.split("?")[0];
    if (req.method === "POST" && path === "/done") {
      let body = "";
      req.on("data", chunk => { body += chunk; });
      req.on("end", () => { res.end(); finish(JSON.parse(body)); });
      return;
    }
    const asset = pages.get(path);
    if (!asset) return res.writeHead(404).end();
    res.writeHead(200, {"Content-Type":asset[0] + "; charset=utf-8", "Content-Security-Policy":"default-src 'self'; img-src 'self' data:"});
    res.end(asset[1]);
  });
  const profile = mkdtempSync(join(temp, "mini-browser-"));
  let browser, timeout;
  try {
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    browser = spawn(chrome, ["--headless", "--no-first-run", "--disable-background-networking", "--disable-gpu",
      "--user-data-dir=" + profile, "http://127.0.0.1:" + server.address().port], {stdio:"ignore"});
    browser.on("error", err => finish({error:err.message}));
    browser.on("exit", code => finish({error:"Chrome exited early: " + code}));
    timeout = setTimeout(() => finish({error:"Browser test timed out"}), 30000);
    const result = await completed;
    if (result.error) throw Error(result.error);
    console.log("Mini App navigation, identity, archive and confirmations passed at 319, 320, 390, 395 and 1280 px.");
  } finally {
    clearTimeout(timeout);
    if (browser?.pid && browser.exitCode === null && browser.signalCode === null) {
      browser.kill();
      await once(browser, "exit");
    }
    server.close();
    rmSync(profile, {recursive:true, force:true, maxRetries:3});
  }
}
module.exports = smoke;
if (require.main === module) run().catch(error => { console.error(error); process.exitCode = 1; });

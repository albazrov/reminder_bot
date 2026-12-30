"use strict";
(async () => {
  const app = window.Telegram?.WebApp;
  const main = document.getElementById("mini-main");
  const modal = document.getElementById("mini-detail");
  const query = new URLSearchParams(location.search);
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  if (!app?.initData) {
    if (main) main.textContent = "Откройте приложение из личного чата с ботом.";
    return;
  }
  app.ready();
  const fail = err => {
    const host = modal?.open ? modal : main;
    if (!host) return;
    host.querySelector("[role=alert]")?.remove();
    const message = el("p", err.message || "Обновите приложение.");
    message.setAttribute("role", "alert");
    host.append(message);
    message.scrollIntoView({block:"nearest"});
  };
  let busy = false;
  const button = (text, fn, cls) => {
    const b = el("button", text, cls);
    b.type = "button";
    b.onclick = async () => {
      if (busy) return;
      busy = b.disabled = true;
      try { await fn(); } catch (e) { fail(e); }
      finally { busy = b.disabled = false; }
    };
    return b;
  };
  const fetchData = async (endpoint, payload) => {
    const response = await fetch(endpoint, {method:"POST",
      headers:payload ? {"Content-Type":"application/json"} : {"X-Telegram-Init-Data":app.initData},
      body:payload ? JSON.stringify(payload) : undefined});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || (response.status === 403 ?
      "Нет доступа. Откройте приложение заново из Telegram." : "Не удалось получить данные. Обновите страницу."));
    return result;
  };
  let catalog;
  try { catalog = await fetchData("directory"); }
  catch (err) { if (main) main.textContent = err.message; return; }
  // Only the caption is numbered. Keep the server name and the selection key intact.
  function captions(rows, title) {
    const groups = new Map();
    for (const row of rows) {
      row.caption = title(row);
      const key = row.caption.trim().replace(/\s+/g," ").toLocaleLowerCase("ru");
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(row);
    }
    for (const group of groups.values()) {
      if (group.length > 1) group.forEach((row,i) => { row.caption += " · №" + (i+1); });
    }
  }
  captions(catalog.services, s => s.name);
  const enabled = catalog.services.filter(s => s.enabled);
  const current = catalog.services.find(s => s.id === query.get("service")) || enabled[0] || catalog.services[0];
  if (!current) return;
  const sid = current.id;
  const month = catalog.months.includes(query.get("month")) ? query.get("month") : catalog.months[0];
  const page = query.get("page") || "services";
  const url = (target, extras = {}) => {
    const route = ["team","editor"].includes(target) ? target : "app";
    const params = new URLSearchParams({service:sid,month,...extras});
    if (route === "app") params.set("page",target);
    if (route === "editor") params.set("team","1");
    return route + "?" + params;
  };
  const nav = el("nav", null, "mini-nav");
  nav.setAttribute("aria-label","Разделы приложения");
  const here = location.pathname.split("/").pop();
  for (const [label,target] of [["Служения","services"],["График","editor"],["Команда","team"],["Ещё","more"]]) {
    const a = el("a",label);
    a.dataset.target = target;
    a.href = url(target);
    if (target === here || (main && target === (page === "services" ? page : "more"))) a.setAttribute("aria-current","page");
    nav.append(a);
  }
  function canLeave() {
    const editing = here === "team" ? changes.length || !document.getElementById("create").hidden :
      here === "editor" ? operations.length || preferenceGuard : modal?.open;
    const pending = here === "team" ? window.document.getElementById("refresh").disabled :
      here === "editor" ? request : busy;
    return !pending && (!editing || confirm("Выйти без сохранения изменений?"));
  }
  nav.addEventListener("click", e => {
    if (!canLeave()) e.preventDefault();
  });
  const paths = {
    assembly:"M3 21h18M5 21V10l7-5 7 5v11M10 21v-6a2 2 0 0 1 4 0v6M12 5V1m-2 2h4M3 12l9-7 9 7",
    broadcast:"M4 4h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V6q0-2 2-2ZM10 8l5 3-5 3ZM8 21h8m-4-3v3",
    sound:"M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0ZM5 11a7 7 0 0 0 14 0M12 18v4m-3 0h6",
    order:"M9 4H6q-2 0-2 2v14q0 2 2 2h12q2 0 2-2V6q0-2-2-2h-3M9 2h6v5H9ZM8 14l3 3 5-6",
    office_cleaning:"M20 2l-8 9m-4-1 6 5-4 7-8-7ZM5 17l3-3m0 6 2-3M5 2v5M2.5 4.5h5M19 13v6m-3-3h6",
    books:"M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14M5 9l4 1m6 0 4-1",
    children:"M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18ZM12 3q-4 6 1 5M8 11v1m8-1v1m-7 3q3 3 6 0",
    gear:"M10 3l.6-1h2.8l.8 2.4 2 .8 2.2-1.1 2 2-1 2.2.8 2 2.3.8v2.8l-2.3.8-.8 2 1 2.2-2 2-2.2-1.1-2 .8-.8 2.4h-2.8l-.8-2.4-2-.8-2.2 1.1-2-2 1-2.2-.8-2-2.3-.8v-2.8l2.3-.8.8-2-1-2.2 2-2 2.2 1.1 2-.8L10 3Zm5.5 9.5a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
    send:"M3 10 21 3l-7 18-3-8-8-3Zm8 3L21 3",
    schedule:"M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M7 3v4m10-4v4M3 10h18m-13 5 3 3 5-5",
    calendar:"M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M7 3v4m10-4v4M3 10h18m-13 4h1m6 0h1m-8 3h1m6 0h1",
    stack:"M12 3 2 8l10 5 10-5-10-5ZM2 12l10 5 10-5M2 16l10 5 10-5",
    users:"M14 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M3 20v-1a6 5 0 0 1 6-5h2a6 5 0 0 1 6 5v1M17 4q6 4 0 8m2 3q3 1 3 5",
    reset:"M3 10a9 9 0 1 1 2 8M3 4v6h6",
    kitchen:"M5 3v5q0 4 4 4t4-4V3M9 3v18m10 0V3q-4 3-4 9h4",
    info:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 16v-5m0-3v.1",
    poll:"M4 20V10m6 10V4m6 16v-7m5 7H2",
    auto:"M10 4q1 7 8 8-7 1-8 8-1-7-8-8 7-1 8-8ZM19 2v6m-3-3h6m-3 12v4m-2-2h4",
    cloud:"M8 18H6a5 5 0 0 1-1-10 7 7 0 0 1 13 1 4.5 4.5 0 0 1 0 9h-2M12 11v10m-3-3 3 3 3-3",
    search:"M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0M16 16l5 5",
  };
  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("class","mini-icon");
    svg.setAttribute("viewBox","0 0 24 24");
    svg.setAttribute("aria-hidden","true");
    const path = document.createElementNS(svg.namespaceURI,"path");
    path.setAttribute("d",paths[name]);
    svg.append(path);
    return svg;
  }
  const serviceIcon = id => icon(Object.hasOwn(paths,id) ? id : "users");
  if (here === "editor" && !document.getElementById("workspace")) return;
  if (here === "team" && !document.getElementById("directory")) return;
  const brand = el("div",null,"mini-brand");
  const mark = el("span",null,"mini-mark");
  mark.append(icon("schedule"));
  mark.setAttribute("aria-hidden","true");
  brand.append(mark,el("strong","Служения"),el("span",catalog.super_admin ? "Суперадмин" : "Админ","mini-role"));
  const reload = el("button",null,"mini-refresh");
  reload.append(icon("reset"));
  reload.type = "button";
  reload.setAttribute("aria-label","Обновить");
  reload.onclick = () => {
    if (main) {
      if (canLeave()) location.reload();
    } else document.getElementById("refresh").click();
  };
  brand.append(reload);
  document.body.prepend(brand,nav);
  const contextLine = () => {
    const context = el("div",current.caption,"mini-service");
    context.prepend(serviceIcon(sid));
    return context;
  };
  const monthTitle = m => {
    const label = new Date(m+"-01T12:00:00Z").toLocaleDateString("ru-RU",{
      month:"long",year:"numeric",timeZone:"UTC"
    }).replace(/\s*г\.$/,"");
    return label[0].toLocaleUpperCase("ru")+label.slice(1);
  };
  function monthPicker() {
    const picker = el("select",null,"month-picker");
    picker.setAttribute("aria-label","Месяц");
    for (const m of catalog.months) picker.add(new Option(monthTitle(m),m));
    picker.value = month;
    picker.onchange = () => {
      if (!canLeave()) { picker.value = month; return; }
      const params = {month:picker.value};
      if (here === "team") {
        const scope = document.getElementById("scope").value;
        if (scope) params.service = scope;
        else params.scope = "all";
      }
      location.assign(url(here,params));
    };
    return picker;
  }
  if (here === "editor") {
    const top = document.querySelector("#workspace .top");
    const picker = monthPicker();
    const settings = document.getElementById("settings");
    settings.before(el("h1","График"),picker);
    top.prepend(contextLine());
    document.body.classList.add("mini-schedule");
  }
  if (here === "team") {
    const directory = document.getElementById("directory");
    const top = el("div",null,"mini-team-top");
    const scope = document.getElementById("scope");
    scope.setAttribute("aria-label","Служение");
    const title = el("div",null,"row");
    title.append(el("h1","Команда"),monthPicker());
    const scopeIcon = el("span",null,"scope-icon");
    function reflectScope() {
      scopeIcon.replaceChildren(serviceIcon(scope.value));
      for (const link of nav.querySelectorAll("a")) {
        link.href = url(link.dataset.target,{service:scope.value || sid});
      }
    }
    scope.parentElement.prepend(scopeIcon);
    scope.addEventListener("change",reflectScope);
    new MutationObserver(reflectScope).observe(scope,{childList:true});
    reflectScope();
    top.append(scope.parentElement,title);
    directory.prepend(top);
    const search = document.getElementById("search");
    const bar = el("label",null,"mini-search");
    search.before(bar);
    search.placeholder = "Найти участника";
    bar.append(icon("search"),search);
    const dock = el("div",null,"mini-team-dock");
    dock.append(document.getElementById("add"));
    directory.append(dock);
    document.body.classList.add("mini-team");
  }
  if (!main) {
    if (here !== "editor" && here !== "team") {
      document.body.classList.add("mini-journal");
      nav.querySelector("a:last-child").setAttribute("aria-current","page");
    }
    return;
  }

  const api = payload => fetchData("app-api", {init_data:app.initData,service:sid,month,payload});
  const row = (title, hint, target, status) => {
    const node = typeof target === "string" ? el("a",null,"linkrow") : button(null,target,"linkrow");
    if (typeof target === "string") node.href = target;
    const wrap = el("span");
    if (status != null) wrap.append(el("small",status ? "Включено" : "Выключено",status ? "badge" : "badge off"),el("br"));
    wrap.append(el("b",title));
    if (hint) wrap.append(el("small",hint));
    node.append(wrap);
    return node;
  };
  const group = (...items) => {
    const g = el("section");
    g.append(...items);
    return g;
  };
  const field = (label,type,value,choices) => {
    const box = el("label",label);
    const input = el(["select","textarea"].includes(type) ? type : "input");
    if (choices) for (const [v,t] of choices) input.add(new Option(t,v));
    if (input.tagName === "INPUT") input.type = type;
    if (type === "checkbox") { input.checked = !!value; box.prepend(input); }
    else { input.value = value ?? ""; box.append(input); }
    box.controlNode = input;
    return box;
  };
  const value = box => box.controlNode.value;
  const pair = (a,b) => {const node=el("div",null,"pair");node.append(a,b);return node;};
  // Only form controls are reusable. A preview's one-use nonce never enters this cache.
  const drafts = new Map();
  let back;
  modal.addEventListener("cancel", event => {
    event.preventDefault();
    if (!busy) back();
  });
  const open = (title,...items) => {
    const parent = modal.open ? [...modal.childNodes] : null;
    const previous = back, offset = modal.scrollTop, focus = document.activeElement;
    back = () => {
      if (!parent) {
        modal.close();
        modal.replaceChildren();
        back = null;
        return;
      }
      modal.replaceChildren(...parent);
      back = previous;
      focus?.focus({preventScroll:true});
      modal.scrollTop = offset;
    };
    const h = el("h2",title); h.id = "mini-title";
    const cross = button("×",back,"mini-close");
    cross.setAttribute("aria-label","Закрыть");
    modal.replaceChildren(cross,h,...items,button(parent ? "Назад" : "Закрыть",back));
    if (!modal.open) modal.showModal();
    else cross.focus({preventScroll:true});
    modal.scrollTop = 0;
  };
  function openForm(key,title,...items) {
    if (!drafts.has(key)) drafts.set(key,items);
    open(title,...drafts.get(key));
  }
  const tiles = (...items) => {
    const hub = el("div",null,"mini-hub");
    for (const [image,title,hint,destination] of items) {
      const tile = row(title,hint,destination);
      tile.prepend(icon(image));
      hub.append(tile);
    }
    return hub;
  };
  const choose = field("Месяц","select",month,catalog.months.map(m=>[m,monthTitle(m)]));
  choose.controlNode.onchange = () => location.assign(url(page,{month:value(choose)}));
  choose.controlNode.setAttribute("aria-label","Месяц");
  const hero = el("div",null,"hero");
  const heading = el("div",null,"mini-head");
  const titles = {services:"Мои служения",tasks:"Задачи",reminders:"Напоминания",form:"График",more:"Ещё"};
  if (page !== "services") {
    const parent = el("a","‹  "+(page === "more" ? "Служения" : current.caption),"mini-parent");
    parent.href = url(page === "more" ? "services" : "more");
    if (page !== "more") parent.prepend(serviceIcon(sid));
    hero.append(parent);
  }
  const title = el("h1",page === "more" ? current.caption : titles[page] || "Ещё");
  if (page === "more") title.prepend(serviceIcon(sid));
  heading.append(title,choose.controlNode);
  hero.append(heading);
  main.replaceChildren(hero);
  const journal = () => row("Журнал напоминаний","История и ближайшие 7 дней","./?"+new URLSearchParams({service:sid,month}));
  if (!current.enabled && page !== "services") { main.append(el("p","Служение выключено.")); return; }
  let info;
  if (current.enabled) {
    try { info = await api({action:"info"}); } catch (e) {
      fail(e);
      if (page !== "services") return;
    }
  }
  const state = info?.draft ? (info.approved ? "Есть правки в черновике" : "Черновик")
    : info?.approved ? "Утверждён" : "Пока нет графика";
  const reminders = "Включено · "+(info?.reminders || []).filter(r=>r.enabled).length;
  if (page === "services") {
    if (info) {
      const summary = el("a",null,"service-card");
      summary.href = url("more");
      const line = el("div",null,"mini-head");
      line.append(serviceIcon(sid),el("b",current.caption),el("span","→"));
      const details = el("div",null,"mini-head");
      details.append(el("span",monthTitle(month)),el("span",state));
      summary.append(line,el("small","Участников · "+info.count+" · активных задач "+info.tasks.filter(t=>t.enabled).length),details);
      main.append(summary);
    }
    const alternatives = catalog.services.filter(s => !info || s.id !== sid);
    if (alternatives.length) {
      const items = alternatives.map(s => {
        const item = row(s.caption,s.enabled ? "Выбрать служение" : "Служение выключено",
          url(s.enabled ? "services" : "team",{service:s.id}));
        item.classList.add("service-row");
        item.prepend(serviceIcon(s.id));
        return item;
      });
      if (items.length <= 2 || !info) main.append(group(...items));
      else {
        const list = el("details",null,"service-list");
        list.append(el("summary","Сменить служение"),group(...items));
        main.append(list);
      }
    }
    if (info) {
      main.append(el("h2","Быстрый доступ"),el("small",current.caption),tiles(
        ["schedule","График",monthTitle(month),url("editor")],
        ["users","Команда","Участники и связи",url("team")],
        ["calendar","Напоминания",reminders,url("reminders")],
        ["stack","Задачи","Назначения и правила",url("tasks")]));
    }
    if (catalog.journal) main.append(group(journal(),row("О системе","Состояние и обновления",()=>{
      open("О системе",el("p","Доступных служений · "+catalog.services.length),
        el("p","Состояние бота и последние обновления доступны в личном чате в разделе «О системе»."),
        journal());
    })));
    return;
  }
  captions(info.tasks, t => t.name);
  const archive = info.archive || [];
  captions(archive, entry => new Date(entry.created_at).toLocaleString("ru-RU", {
    timeZone:"Europe/Moscow", dateStyle:"short", timeStyle:"medium",
  }) + " МСК");
  const save = async payload => {
    await api({...payload,version:info.version});
    location.reload();
  };
  const primary = (label,fn)=>button(label,fn,"primary");
  function personal(t) {
    const body=field("Личный шаблон задачи","textarea",t.template);
    captions(t.rules, r => r.name || "Нет привязки");
    openForm("personal:"+t.key,t.caption,el("p","Личные напоминания получают назначенные участники с включёнными уведомлениями."),
      ...t.rules.map(r=>el("p",r.caption+" · за "+r.days+" дн. · "+r.time+" · "+
        (r.enabled && r.notifications ? "Включено" : "Выключено"))),
      body,el("small","Пустое поле возвращает встроенный текст. Личные настройки участников сохраняются."),
      primary("Сохранить",()=>save({action:"personal",key:t.key,body:value(body).trim()||null})));
  }
  function dependency(t) {
    const mode = field("Тип связи","select",t.requires_any.length ? t.dependency_mode || "required" : "",
      [["","Без связи"],["preferred","Желательная"],["required","Обязательная"]]);
    const options = info.tasks.filter(a=>a.key!==t.key).map(a=>[a.key,field(a.caption,"checkbox",t.requires_any.includes(a.name))]);
    openForm("dependency:"+t.key,"Связь · "+t.caption,mode,el("p","Основные задачи"),...options.map(([,box])=>box),
      primary("Сохранить",()=>save({action:"dependency",key:t.key,mode:value(mode)||null,
        anchors:value(mode) ? options.filter(([,b])=>b.controlNode.checked).map(([k])=>k) : []})));
  }
  function editTask(t) {
    const enabled=field("Включена","checkbox",t.enabled);
    const label=field("Обозначать в графике","checkbox",t.show_schedule_label);
    const range=n=>Array.from({length:n},(_,i)=>[i+1,i+1]);
    const min=field("Минимум","select",t.people_needed,range(5));
    const max=field("Максимум","select",t.people_max,range(6));
    const difficulty=field("Сложность","select",t.difficulty,range(3));
    const day=field("День задачи","select",t.day_offset,[["","По служению"],
      ...Array.from({length:13},(_,i)=>[i-6,["Вс","Пн","Вт","Ср","Чт","Пт","Сб"][((i+1)%7)]+" · вс "+(i>6?"+":"")+(i-6)])]);
    openForm("task:"+t.key,t.caption,enabled,label,pair(min,max),day,difficulty,
      el("small","Изменение дня влияет на графики текущего и следующих месяцев. Перед переходом в другой раздел сохраните правки."),
      primary("Сохранить",()=>save({action:"task",key:t.key,enabled:enabled.controlNode.checked,
        show_schedule_label:label.controlNode.checked,min:+value(min),max:+value(max),
        difficulty:+value(difficulty),day_offset:value(day)===""?null:+value(day)})),
      group(row("Команда","Назначено · "+t.count,url("team")),row("Связь",t.requires_any.join(" или ")||"Без связи",()=>dependency(t)),
        row("Личные напоминания и тексты","Правил · "+t.rules.length,()=>personal(t))));
  }
  function editGroup(r) {
    const active=field("Включено","checkbox",r?.enabled??true);
    const task=field("Для кого","select","",[["","Всё служение"],...info.tasks.filter(t=>t.enabled).map(t=>[t.key,t.caption])]);
    const days=field("За сколько дней","select",r?.reminder_days??1,Array.from({length:7},(_,i)=>[i,i||"В день служения"]));
    const time=field("Время","time",r?.reminder_time||"19:00");
    const ttl=field("Срок в часах · 1–47","number",r?.ttl_hours);
    const text=field("Свой текст","textarea",r?.body);
    openForm("group:"+(r?.id??"new"),r?.task||"В общий чат",r ? active : task,pair(days,time),ttl,text,
      el("small","Оставьте поля срока и текста пустыми для настроек по умолчанию."),
      primary(r?"Сохранить":"Добавить и включить",()=>save({action:"group",id:r?.id??null,
        key:r?null:value(task)||null,enabled:active.controlNode.checked,days:+value(days),time:value(time),
        ttl:value(ttl)?+value(ttl):null,body:value(text).trim()||null})));
  }
  function archiveHistory() {
    const entries = archive.map(entry => row(entry.caption, entry.reason + " · " + (entry.actor || "Автор неизвестен"),
      () => preview("restore", entry)));
    open("Архив черновиков", el("p",current.caption + " · " + choose.controlNode.selectedOptions[0].text),
      entries.length ? el("p","Выберите версию для просмотра перед восстановлением.") :
        el("p","За этот месяц в архиве пока нет черновиков."), ...entries);
  }
  async function preview(kind, entry) {
    const request = {action:"prepare",kind};
    if (kind === "restore") request.archive_id = entry.id;
    const result=await api(request);
    const labels={launch:"Отправить сейчас?",close:"Остановить опрос",calculate:"Сохранить черновик",excel:"Утвердить из Excel",
      archive:"Архивировать черновик",restore:"Восстановить черновик"};
    const items=[el("pre",result.preview)];
    if (entry) items.unshift(el("p",entry.caption + " · " + entry.reason + " · " + (entry.actor || "Автор неизвестен")));
    if (info.draft && ["calculate","excel"].includes(kind)) items.push(el("p","Текущий черновик будет заменён.","warn"));
    if (kind==="excel") items.push(el("p","График станет действующим. Отправка в чат отдельно.","warn"));
    if (kind==="calculate" && info.poll?.open) items.push(el("p","Опрос идёт. Новые ответы не изменят сохранённый черновик.","warn"));
    const destination = {archive:"more",restore:"editor",calculate:"editor",excel:"editor"};
    open("Предпросмотр",...items,primary(labels[kind],async()=>{
      await api({action:"commit",nonce:result.nonce});
      location.assign(url(destination[kind] || "form"));
    }));
  }
  if(page==="tasks"){
    main.append(el("h2","Задачи команды"),el("p","Выберите задачу, чтобы настроить команду и правила."),group(...info.tasks.map(t=>row(t.caption,"Мест · "+t.people_needed+(t.people_max!==t.people_needed?"–"+t.people_max:"")+" · назначено "+t.count,()=>editTask(t),t.enabled))));
  } else if(page==="reminders"){
    main.append(el("h2","В общий чат"),el("p",info.channels.join(" и ")||"Чат не привязан"),
      group(...info.reminders.map(r=>row(r.task||"Всё служение",(r.reminder_days?"За "+r.reminder_days+" дн.":"В день служения")+" · "+r.reminder_time+
        (r.body?" · свой текст":" · по шаблону"),()=>editGroup(r),r.enabled)), row("+ Добавить напоминание","",()=>editGroup(null))),
      row("Шаблон служения",info.default?"Свой текст":"Встроенный",()=>{
        const body=field("Свой текст","textarea",info.default);
        openForm("default","Шаблон служения",body,el("small","Встроенный шаблон"),el("pre",info.builtin),
          primary("Сохранить",()=>save({action:"default",body:value(body).trim()||null})));
      }),el("h2","Личные по задачам"),group(...info.tasks.map(t=>row(t.caption,"Правил · "+t.rules.length,()=>personal(t)))));
  } else if(page==="form"){
    const poll=info.poll;
    main.append(el("h2","Как составить график?"),el("p",state+" · участников "+info.count));
    if(poll?.open) main.append(el("p","Опрос идёт до "+new Date(poll.deadline).toLocaleString("ru-RU",{timeZone:"Europe/Moscow"})+" МСК · ответили "+poll.answered+" из "+info.count,"warn"));
    main.append(group(row("Настройки опроса","Продолжительность · "+info.duration+" дн.",url("editor",{panel:"poll"})),
      row("Тексты и вид отправки","Общие настройки служения",url("editor",{panel:"settings"}))));
    const source = (image,label,detail,action) => {
      const item = row(label,detail,()=>preview(action));
      item.classList.add("service-row");
      item.prepend(icon(image));
      return item;
    };
    if(poll?.open) main.append(source("poll","Остановить опрос","Проверить ответы","close"));
    if(info.can_launch && month===catalog.months[1]) main.append(source("poll","Запустить сейчас","Опрос в Telegram · "+info.duration+" дн.","launch"));
    main.append(source("auto",poll?"Предварительный график по ответам":"Авто · рассчитать график","Проверить расчёт перед сохранением","calculate"),
      source("cloud","Загрузить с Яндекс Диска","Проверить файл Excel","excel"));
  } else {
    main.append(tiles(
      ["stack","Задачи","Назначения и связи",url("tasks")],
      ["send","Напоминания",reminders,url("reminders")],
      ["gear","Настройки","Чаты и шаблоны",()=>open("Настройки",contextLine(),
        group(row("Групповые чаты",info.channels.join(" · ") || "Не подключены",()=>
          open("Групповые чаты",el("p","Настройте подключение в Telegram через карточку служения → Настройки → Групповой чат."))),
          row("Напоминания",reminders,url("reminders")),row("Тексты и вид отправки","Опрос и публикация",url("editor",{panel:"settings"}))))],
      ["info","Справка","Как работать с графиком",()=>open("Справка",
        el("p","Выберите месяц в «Графике». Сформируйте график по опросу, автоматически или из файла."),
        el("p","Чтобы изменить назначения, создайте черновик. Для напоминаний используется утверждённая версия."),
        el("p","После проверки утвердите график. Для публикации отдельно подтвердите отправку."),
        row("К графику",monthTitle(month),url("editor")))]),
      el("h2","Планирование"),el("p",monthTitle(month)+" · "+state),
      group(row("Сформировать график","Опрос, авто или Яндекс Диск",url("form")),
        row("Информация и параметры","История, сводка, тексты и публикация",url("editor",{panel:"settings"}))));
    const actions = [row("Архив черновиков", "Версий за месяц · " + archive.length, archiveHistory)];
    if (info.draft) actions.push(row("Архивировать черновик","Убрать из работы и сохранить в архиве",()=>preview("archive")));
    main.append(group(...actions));
  }
  if(catalog.journal) main.append(journal());
})();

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
    if ([401,403].includes(response.status) && Date.now() >=
        (Number(new URLSearchParams(app.initData).get("auth_date"))+3600)*1000)
      throw new Error("Сеанс завершён. Откройте приложение заново из Telegram.");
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
    if (route === "editor") {
      params.set("team","1");
      if (extras.panel && ["form","settings","more"].includes(page)) params.set("from",page);
    }
    return route + "?" + params;
  };
  const nav = el("nav", null, "mini-nav");
  nav.setAttribute("aria-label","Разделы приложения");
  const here = location.pathname.split("/").pop();
  for (const [label,target] of [["Служения","services"],["График","editor"],["Команда","team"],["Ещё","more"]]) {
    if (current.scoped && !["services", "editor"].includes(target)) continue;
    const a = el("a",label);
    a.dataset.target = target;
    a.href = url(target);
    if (target === here || (main && target === (page === "services" || current.scoped ? "services" : page==="form" ? "editor" : "more"))) a.setAttribute("aria-current","page");
    nav.append(a);
  }
  function canLeave() {
    const editing = here === "team" ? changes.length || suspendedCreate || !document.getElementById("create").hidden :
      here === "editor" ? operations.length || preferenceGuard || formDrafts.size || publicationDraft.version : modal?.open;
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
    star:"m12 2 3 6 7 1-5 5 1 7-6-3-6 3 1-7-5-5 7-1Z",
    pie:"M12 2v10h10A10 10 0 1 1 12 2Zm3 0q6 1 7 7h-7Z",
    cloth:"M4 3h16v18H4zM4 8h16M8 3v18",
    flag:"M5 22V3h14l-3 5 3 5H5",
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
  brand.append(mark,el("strong","Служения"),el("span",catalog.super_admin ? "Суперадмин" : current.scoped ? "Ответственный" : "Админ","mini-role"));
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
    scope.addEventListener("change",()=>queueMicrotask(reflectScope));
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
    const header = el("div",null,"sheet-head");
    header.append(h,cross);
    const footer = el("div",null,"sheet-footer");
    footer.append(button(parent ? "Назад" : "Закрыть",back));
    for (const item of items) if (item.classList.contains("primary")) footer.append(item);
    modal.replaceChildren(header,...items.filter(item=>!item.classList.contains("primary")),footer);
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
  const titles = {poster:"Афиша",settings:"Настройки",system:"О системе",services:"Мои служения",tasks:"Задачи",reminders:"Напоминания",form:"График",more:"Ещё"};
  if (page !== "services") {
    const parent = el("a","‹  "+(["more","system"].includes(page) ? "Служения" : page==="poster" ? "Ещё" : current.caption),"mini-parent");
    parent.href = url(["more","system"].includes(page) ? "services" : "more");
    if (!["more","system","poster"].includes(page)) parent.prepend(serviceIcon(sid));
    if (page==="form") parent.append(" / Формирование");
    hero.append(parent);
  }
  const title = el("h1",page === "more" ? current.caption : titles[page] || "Ещё");
  if (page === "more") title.prepend(serviceIcon(sid));
  heading.append(title);
  if (page==="form") {
    const gear=el("a",null,"form-gear");
    gear.href=url("editor",{panel:"settings"});
    gear.setAttribute("aria-label","Информация и параметры");
    gear.append(icon("gear"));
    heading.append(choose.controlNode,gear);
  }
  main.dataset.page = page;
  hero.append(heading);
  main.replaceChildren(hero);
  const journal = () => row("Журнал напоминаний","История и ближайшие 7 дней","./?"+new URLSearchParams({service:sid,month}));
  if (current.scoped && page !== "services") {
    main.replaceChildren(el("p","Вам доступно назначение на выбранные задачи."),
      row("Открыть график",current.caption,url("editor")));
    return;
  }
  if(page==="poster"){
    await window.mountPoster(main,app.initData,catalog.super_admin);
    return;
  }
  if (page === "system" && catalog.journal) {
    const metrics = catalog.system || {};
    const gib = bytes=>bytes==null ? "Нет данных" : (bytes/2**30).toLocaleString("ru",{maximumFractionDigits:1})+" ГиБ доступно";
    const seconds = metrics.uptime_seconds;
    const uptime = seconds==null ? "Нет данных" : Math.floor(seconds/86400)+" д. "+Math.floor(seconds/3600)%24+" ч. "+Math.floor(seconds/60)%60+" мин.";
    const values = [["Память",gib(metrics.ram_available)],["Диск",gib(metrics.disk_available)],
      ["Время работы",uptime],["Часовой пояс",metrics.timezone || "Нет данных"]];
    main.append(group(...values.map(([label,value])=>{
      const item=el("div",null,"metric");
      item.append(el("b",label),el("span",value));
      return item;
    })),group(journal()),el("p","История обновлений доступна в личном чате с ботом."));
    return;
  }
  if (!current.enabled && page !== "services") { main.append(el("p","Служение выключено.")); return; }
  let info;
  if (current.enabled && !current.scoped) {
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
          url(s.scoped ? "editor" : s.enabled ? "services" : "team",{service:s.id}));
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

    if (catalog.journal) main.append(group(journal(),row("О системе","Состояние и обновления",url("system"))));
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
  function fold(title,subtitle,...children) {
    const details=el("details",null,"task-fold");
    const header=el("summary",title);
    header.append(el("small",typeof subtitle==="function"?"":subtitle));
    if (typeof subtitle === "function") {
      const refresh=()=>{header.lastChild.textContent=subtitle();};
      details.addEventListener("change",refresh);
      refresh();
    }
    details.append(header,...children);
    return details;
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
    const state=el("span",null,"badge");
    const status=el("div",null,"mini-head");
    status.append(state,el("small",t.requires_any.length?"Связанная задача":"Основная задача"));
    const toggle=button("",()=>{enabled.controlNode.checked=!enabled.controlNode.checked; reflect();});
    const mark=button("",()=>{label.controlNode.checked=!label.controlNode.checked; reflect();});
    function reflect(){
      state.textContent=enabled.controlNode.checked?"Включена":"Выключена";
      state.className=enabled.controlNode.checked?"badge":"badge off";
      toggle.textContent=enabled.controlNode.checked?"Выключить":"Включить";
      mark.textContent=label.controlNode.checked?"Обозначать · да":"Обозначать · нет";
      mark.setAttribute("aria-pressed",String(label.controlNode.checked));
    }
    reflect();
    let frequency = t.frequency || "every";
    const modes = {every:"Каждый день служения",selected:"Выборочно"};
    const period = row("Периодичность",modes[frequency],()=>{
      const choices = Object.entries(modes).map(([key,title])=>{
        const choice = row(title,key==="every"?"На каждую дату графика.":"Выберите даты при подготовке каждого месяца.",()=>{
          frequency = key;
          period.querySelector("small").textContent=title;
          back();
        });
        choice.setAttribute("aria-pressed",String(key===frequency));
        if (key===frequency) choice.append(el("b","✓"));
        return choice;
      });
      open("Периодичность",el("h3",t.caption),el("p","Как часто нужен ответственный?"),group(...choices),
        el("p","После сохранения задачи правило применяется при следующей подготовке. Существующий график сохранится.","note"));
    });
    openForm("task:"+t.key,t.caption,status,pair(toggle,mark),
      group(fold("Команда",()=>value(min)+"–"+value(max)+" мест · назначено "+t.count,pair(min,max),row("Участники",t.caption,url("team"))),
      fold("День",()=>day.controlNode.selectedOptions[0]?.textContent || "По служению",day),
      period,
      row("Связь",t.requires_any.join(" или ")||"Без связи",()=>dependency(t)),
      fold("Сложность",()=>value(difficulty)+" из 3",difficulty),
      row("Напоминания","Лично исполнителям · "+t.rules.length,()=>personal(t))),
      fold("Назначено · "+t.count,"Участники задачи",
        ...(t.assigned||[]).map(name=>el("p",name)),row("Открыть команду",t.caption,url("team"))),
      el("small","Изменение дня влияет на графики текущего и следующих месяцев. Перед переходом в другой раздел сохраните правки."),
      primary("Сохранить",()=>save({action:"task",key:t.key,frequency,enabled:enabled.controlNode.checked,
        show_schedule_label:label.controlNode.checked,min:+value(min),max:+value(max),
        difficulty:+value(difficulty),day_offset:value(day)===""?null:+value(day)})));
  }
  function reminderSample(body,task) {
    const first = new Date(month+"-01T12:00:00Z");
    first.setUTCDate(1+(7-first.getUTCDay())%7);
    const example = task || info.tasks.find(t=>t.enabled)?.caption || "Задача";
    const assignments = example+" · Анна";
    const fields = new Map(Object.entries({
      service_name:current.caption, sunday_date:first.toLocaleDateString("ru-RU",{timeZone:"UTC"}),
      task:example, task_responsibles:"Анна",task_assignments:assignments,week_task_assignments:assignments,
      event_notes:"", informational_notes:"",
    }));
    return (body||info.default||info.builtin||"").replace(/\{\{|\}\}|\{(\w+)\}/g,
      (token,key)=>key ? fields.get(key) ?? token : token[0]);
  }
  function decodeBody(body) {
    const decode = s=>new TextDecoder("utf-8",{fatal:true}).decode(Uint8Array.from(
      atob(s.replaceAll("-","+").replaceAll("_","/")), c=>c.charCodeAt(0)));
    let text="", pos=0;
    const links=[];
    for(const m of (body||"").matchAll(/\[\[nbc-link:([\w-]+):([\w-]+)\]\]/g)){
      text+=body.slice(pos,m.index);
      const start=text.length;
      text+=decode(m[2]);
      links.push({start,end:text.length,url:decode(m[1])});
      pos=m.index+m[0].length;
    }
    return {text:text+(body||"").slice(pos),links};
  }
  function linkControls(box,initial,sample){
    const input=box.controlNode, data=decodeBody(initial);
    input.value=data.text;
    const tools=el("div",null,"notice-tools"), address=field("","url","");
    const nodes={noticePreview:sample,noticeLinkHint:el("small"),noticeError:el("small"),
      linkError:el("small"),linkForm:el("div"),linkUrl:address.controlNode,linkLabel:el("b")};
    const $=key=>nodes[key];
    for(const [key,title] of Object.entries({linkAdd:"🔗 Вставить ссылку",linkApply:"Применить",linkCancel:"Отмена",linkRemove:"Снять ссылку"})){
      nodes[key]=el("button",title);nodes[key].type="button";
    }
    address.prepend(nodes.linkLabel);
    nodes.linkForm.hidden=true;
    nodes.linkForm.append(address,nodes.linkError,nodes.linkApply,nodes.linkCancel,nodes.linkRemove);
    tools.append(nodes.linkAdd,nodes.noticeLinkHint,nodes.noticeError,nodes.linkForm);
    const renderNotice=(part,task)=>part?reminderSample(part,task):"";
    const tokens=el("div",null,"notice-tokens");
    tools.append(tokens);
    function variables(task){
      const keys="service_name sunday_date task_assignments week_task_assignments informational_notes event_notes"+(task?" task task_responsibles":"");
      if(tokens.dataset.keys===keys)return;
      tokens.dataset.keys=keys;
      tokens.replaceChildren(...keys.split(" ").map(key=>{
        const token=el("button","{"+key+"}");
        token.type="button";
        token.onclick=()=>{
          if(input.readOnly)return;
          rememberRange();
          input.setRangeText(token.textContent,input.selectionStart,input.selectionEnd,"end");
          input.focus();update();
        };
        return token;
      }));
    }
    const update=()=>input.dispatchEvent(new Event("input"));
    const encode=s=>btoa(String.fromCharCode(...new TextEncoder().encode(s)))
      .replaceAll("+","-").replaceAll("/","_").replaceAll("=","");
    let edited=null;
    function rememberRange(){
      edited={start:input.selectionStart,end:input.selectionEnd};
    }
    input.addEventListener("beforeinput",rememberRange);
    const api=noticeLinks(input,data.links,update);
    return {tools,preview(task){variables(task);api.preview(task);},save(){
      if(api.active())throw Error("Примените ссылку или отмените изменение.");
      let body=input.value.trim();
      for(const l of api.save().reverse()){
        body=body.slice(0,l.start)+"[[nbc-link:"+encode(l.url)+":"+encode(body.slice(l.start,l.end))+"]]"+body.slice(l.end);
      }
      return body||null;
    }};
    function noticeLinks(input,initial,update){
      let links=structuredClone(initial||[]),previous=input.value,selection=null;
      const form=$('linkForm'),url=$('linkUrl'),error=$('linkError');
      function close(){
        form.hidden=true;input.readOnly=false;
        const {start,end}=selection;selection=null;
        input.focus();input.setSelectionRange(start,end);update();
      }
      function edit(link){
        $('noticeError').textContent='';const start=link?.start??input.selectionStart,end=link?.end??input.selectionEnd;
        const prefix=input.value.slice(0,start).replace(/\{\{|\}\}/g,"");
        if(start===end||prefix.lastIndexOf("{")>prefix.lastIndexOf("}")||!input.value.slice(start,end).trim()||/[{}\n]/.test(input.value.slice(start,end))){
          $('noticeError').textContent='Выделите слова в тексте без переменных и переносов строки.';return;
        }
        const overlaps=links.filter(l=>start<l.end&&end>l.start);
        if(overlaps.length>1){$('noticeError').textContent='Выберите одну ссылку.';return}
        const current=overlaps[0];
        const words=input.value.slice(start,end);
        selection=current||{start:start+words.length-words.trimStart().length,end:start+words.trimEnd().length};
        input.readOnly=true;form.hidden=false;error.textContent='';
        $('linkLabel').textContent='Ссылка для «'+input.value.slice(selection.start,selection.end)+'»';
        $('linkRemove').hidden=!current;url.value=current?.url||'';url.focus();
      }
      $('linkAdd').onclick=()=>edit();
      $('linkCancel').onclick=close;
      $('linkRemove').onclick=()=>{links=links.filter(l=>l!==selection);close()};
      $('linkApply').onclick=()=>{
        const address=url.value.trim();
        try{const parsed=new URL(address);if(!/^https:\/\//i.test(address)||parsed.username||parsed.password||/[\s<>]/.test(address))throw Error()}
        catch{error.textContent='Укажите полный адрес, начинающийся с https://';return}
        links=links.filter(l=>l!==selection).concat({...selection,url:address}).sort((a,b)=>a.start-b.start);
        close();
      };
      return {
        active:()=>!!selection,
        save:()=>links.map(l=>{const shift=input.value.length-input.value.trimStart().length;return {...l,start:l.start-shift,end:l.end-shift}}),
        preview(task){
          const text=input.value;
          if(text!==previous){
            let a=0,b=0;
            while(a<Math.min(previous.length,text.length)&&previous[a]===text[a])a++;
            while(b<Math.min(previous.length,text.length)-a&&previous.at(-1-b)===text.at(-1-b))b++;
            const delta=text.length-previous.length;
            if(edited){
              const {start,end}=edited;
              if(previous.slice(0,start)===text.slice(0,start) && end+delta>=start &&
                 previous.slice(end)===text.slice(end+delta)){
                a=start;b=previous.length-end;
              }
            }
            links=links.flatMap(l=>l.end<=a?[l]:l.start>=previous.length-b?[{...l,start:l.start+delta,end:l.end+delta}]:[]);
            previous=text;
          }
          edited=null;
          const out=$('noticePreview');
          $('noticeLinkHint').textContent=links.length
            ?'Чтобы изменить или снять ссылку, нажмите на неё в предпросмотре.'
            :'Выделите слова в тексте и нажмите «Вставить ссылку».';
          if(!links.length)return;
          out.replaceChildren();
          let cursor=0;
          for(const l of links){
            const label=text.slice(l.start,l.end);
            const word=document.createElement('button');
            word.type='button';word.textContent=label;word.title=l.url;word.className='notice-link';
            word.onclick=()=>edit(l);out.append(renderNotice(text.slice(cursor,l.start),task),word);cursor=l.end;
          }
          out.append(renderNotice(text.slice(cursor),task));
        }
      };
    }
  }
  function editGroup(r) {
    const active=field("Включено","checkbox",r?.enabled??true);
    const task=field("В общий чат · о чём напомнить","select","",[["","Всё служение"],...info.tasks.filter(t=>t.enabled).map(t=>[t.key,t.caption])]);
    const days=field("Когда","select",r?.reminder_days??1,Array.from({length:7},(_,i)=>[i,i ? "За "+i+" "+(i===1?"день":i<5?"дня":"дней") : "В день служения"]));
    const time=field("Время, МСК","time",r?.reminder_time||"19:30");
    const ttl=field("Срок жизни","select",r?.ttl_hours??"",[["","По служению"+(info.ttl?" · "+info.ttl+" ч":"")],
      ...Array.from({length:47},(_,i)=>[i+1,(i+1)+" ч"])]);

    const text=field("Свой текст","textarea",r?.body);
    const source=field("Источник текста","select",r?.body?"own":"default",[["default","По умолчанию"],["own","Свой текст"]]);
    const sample=el("pre",null,"template-sample");
    const previewText=el("pre",null,"template-sample");
    const links=linkControls(text,r?.body,sample);
    function renderText(){
      text.hidden=value(source)!=="own";
      const selectedTask=r ? r.task : info.tasks.find(t=>t.key===value(task))?.caption;
      const fallback=selectedTask ? info.task_builtin : info.default || info.builtin;
      previewText.hidden=!text.hidden;
      previewText.textContent=decodeBody(fallback).text;
      links.tools.hidden=text.hidden;
      sample.textContent=reminderSample(text.hidden ? decodeBody(fallback).text : value(text)||decodeBody(fallback).text,selectedTask);
      if(!text.hidden)links.preview(selectedTask);
    }
    task.controlNode.onchange=source.controlNode.onchange=text.controlNode.oninput=renderText;
    renderText();
    openForm("group:"+(r?.id??"new"),r?.task||(r?"В общий чат":"Новое напоминание в чат"),active,...(r ? [] : [task]),pair(days,time),ttl,source,text,links.tools,previewText,
      el("b","Предпросмотр · "+monthTitle(month)),el("small","Пример на условных данных"),sample,
      el("small","Оставьте поля срока и текста пустыми для настроек по умолчанию."),
      primary("Сохранить",()=>save({action:"group",id:r?.id??null,
        key:r?null:value(task)||null,enabled:active.controlNode.checked,days:+value(days),time:value(time),
        ttl:value(ttl)?+value(ttl):null,body:text.hidden?null:links.save()})));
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
  if(page==="settings"){
    main.append(el("h2",current.caption),el("p","Включено · Москва, UTC+3"),group(
      row("Групповые чаты",info.channels.join(" · ") || "Не подключены",()=>
        open("Групповые чаты",el("p","Настройте подключение в Telegram через карточку служения → Настройки → Групповой чат."))),
      row("Напоминания",reminders,url("reminders")),
      row("Тексты","Опрос и публикация графика",url("editor",{panel:"texts"})),
      row("Вид отправки","Текст или картинка",url("editor",{panel:"view"})),
      row("Параметры опроса","Время, сроки и нагрузка",url("editor",{panel:"poll"}))));
    if(catalog.super_admin) {
      const admins = el("section",null,"info-panel");
      admins.append(el("b","Администраторы"),el("small",(info.admins||[]).join(" · ") || "Не назначены"));
      main.append(admins);
    }
  } else if(page==="tasks"){
    const taskIcon = name => /старш/i.test(name) ? "star" : /пирог/i.test(name) ? "pie" :
      /скатерт/i.test(name) ? "cloth" : /стаж/i.test(name) ? "flag" : "users";
    main.append(el("h2","Задачи команды"),el("p","Выберите задачу, чтобы настроить команду и правила."),
      group(...info.tasks.map(t=>{
        const item=row(t.caption,"Мест · "+t.people_needed+(t.people_max!==t.people_needed?"–"+t.people_max:"")+" · назначено "+t.count,()=>editTask(t));
        const name=item.querySelector("b");
        name.prepend(icon(taskIcon(t.name)));
        name.append(el("span",t.enabled?"✓ Включена":"Ⅱ Выключена",t.enabled?"badge":"badge off"));
        return item;
      })));
  } else if(page==="reminders"){
    const template = report=>{
      const key=report?"report":"default";
      const body=field("Свой текст","textarea",info[key]);
      if(!report){
        const sample=el("pre",null,"template-sample");
        const links=linkControls(body,info.default,sample);
        const source=field("Источник текста","select",info.default?"own":"default",[["default","Встроенный"],["own","Свой текст"]]);
        source.controlNode.onchange=body.controlNode.oninput=()=>{
          links.tools.hidden=body.hidden=value(source)!=="own";
          sample.textContent=reminderSample(body.hidden?info.builtin:value(body)||info.builtin);
          if(body.hidden)return;
          links.preview();
        };
        body.controlNode.oninput();
        return openForm(key,"Шаблон по умолчанию",source,body,links.tools,el("b","Предпросмотр · "+monthTitle(month)),sample,
          primary("Сохранить",()=>save({action:key,body:body.hidden?null:links.save()})));
      }
      openForm(key,report?"Отчёт админам":"Шаблон служения",body,el("small","Встроенный шаблон"),
        el("pre",report?info.report_builtin:info.builtin),primary("Сохранить",()=>save({action:key,body:value(body).trim()||null})));
    };
    function serviceSample(){
      const body=info.reminders.find(r=>r.enabled&&!r.task)?.body||info.default||info.builtin;
      const {text,links}=decodeBody(body), out=el("pre",null,"template-sample");
      let cursor=0;
      for(const l of links){
        const a=el("a",text.slice(l.start,l.end));
        if(/^https:\/\//i.test(l.url))a.href=l.url;
        a.target="_blank";a.rel="noopener noreferrer";
        if(cursor<l.start)out.append(reminderSample(text.slice(cursor,l.start)));
        out.append(a);cursor=l.end;
      }
      if(cursor<text.length)out.append(reminderSample(text.slice(cursor)));
      return out;
    }
    const forecast = el("div");
    const rules = info.reminders.map(r=>{
      const item=row(r.task||"Всё служение",(r.reminder_days?"За "+r.reminder_days+" дн.":"В день служения")+" · "+r.reminder_time+
        (r.body?" · свой текст":" · по шаблону"),()=>editGroup(r));
      item.classList.add("reminder-rule");
      item.querySelector("b").append(el("span",r.enabled?"✓ Включено":"Ⅱ Выключено",r.enabled?"badge":"badge off"));
      return item;
    });
    if (catalog.journal && info.reminders.some(r=>r.enabled)) {
      fetchData("api/forecast?"+new URLSearchParams({service:sid})).then(data=>{
        const next=data.cards.find(card=>!card.warning);
        if (!next) return;
        const stamp = new Date(next.planned_at).toLocaleString("ru-RU",{
          day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit",timeZone:"Europe/Moscow",
        });
        const matches=info.reminders.filter(rule=>rule.enabled && (rule.task||null)===(next.task||null));
        if (matches.length===1) {
          rules[info.reminders.indexOf(matches[0])].querySelector("b").after(el("small","Ближайшая отправка · "+stamp,"next-send"));
        } else {
          forecast.append(row("Ближайшая отправка · "+stamp,next.task||"Всё служение",journal().href));
        }
      }).catch(()=>{ /* The journal remains available if the forecast cannot load. */ });
    }
    main.append(el("h2","В общий чат"),el("p",current.caption+" · "+(info.channels.join(" и ")||"Чат не привязан")+" · время МСК"),
      group(forecast,...rules, row("+ Добавить напоминание","Отправка в общий чат",()=>editGroup(null))),
      group(row("Напоминания по задачам","Лично исполнителям в Telegram",()=>open("Напоминания по задачам",
        group(...info.tasks.map(t=>row(t.caption,"Правил · "+t.rules.length,()=>personal(t))))))),
      el("h2","Шаблоны служения"),group(row("Шаблон по умолчанию",info.default?"Свой текст":"Встроенный · для общего чата",()=>template(false)),
        row("Отчёт админам",info.report?"Свой текст":"Встроенный · для администраторов",()=>template(true))),
      button("Предпросмотр для служения",()=>open("Предпросмотр для служения",
        el("h3",current.caption+" · "+monthTitle(month)),el("small","Пример на условных данных"),
        serviceSample()),"wide"));
  } else if(page==="form"){
    const poll=info.poll;
    const missing = info.tasks.filter(t=>t.enabled && t.frequency==="selected" && !t.selected);
    const chosen = info.tasks.filter(t=>t.enabled && t.frequency==="selected" && t.selected)
      .map(t=>t.caption+" · "+(t.selected.map(d=>d.slice(8)+"."+d.slice(5,7)).join(", ") || "Нет весь месяц"));
    const hint = missing.length ? "Укажите даты · "+missing.map(t=>t.caption).join(", ") : chosen.join(" / ");
    main.append(group(row("Даты задач",hint || "Каждый день служения",url("editor",{panel:"dates"}))));
    const total = (info.calendar||[]).reduce((n,d)=>n+(d.assignments??d.count),0);
    const summary = row(info.draft?"Черновик":state,"",url("editor"));
    summary.append(el("small",info.calendar?.length?"Назначений · "+total:"Участников · "+info.count));
    const dates = el("div",null,"formation-days");
    for (const {day,count,missing} of info.calendar || []) {
      const cell=el("span",day.slice(8)+"."+day.slice(5,7),missing?"vacant":"");
      cell.append(el("small",missing?"−"+missing:count?"В сборе":"Нет"));
      dates.append(cell);
    }
    main.append(group(summary,dates),el("h2","Как составить график?"));
    if(poll?.open) main.append(el("p","Опрос идёт до "+new Date(poll.deadline).toLocaleString("ru-RU",{timeZone:"Europe/Moscow"})+" МСК · ответили "+poll.answered+" из "+info.count,"warn"));
    const methods = el("div",null,"formation-methods");
    const picker=el("details",null,"method-picker");
    const selection=el("summary");
    picker.append(selection,methods);
    const detail = el("div",null,"formation-detail");
    const submit = primary("",()=>preview(submit.dataset.action));
    const footer = el("div",null,"formation-submit");
    footer.append(submit);
    main.append(picker,detail,footer);
    const addMethod = (image,label,detail,action) => {
      const item = row(label,detail,()=>selectMethod(item,label,action));
      item.classList.add("service-row");
      item.prepend(icon(image));
      methods.append(item);
      if (methods.childElementCount===1) selectMethod(item,label,action);
      else item.setAttribute("aria-pressed","false");
    };
    function selectMethod(item,label,action) {
      selection.replaceChildren(item.querySelector("svg").cloneNode(true),item.querySelector("span").cloneNode(true));
      picker.open=false;
      for (const method of methods.children) method.setAttribute("aria-pressed",String(method===item));
      const survey = action === "launch" || action === "close";
      if (action==="launch") {
        selection.querySelector("b").textContent="Опрос";
        selection.querySelector("small").textContent="Узнать, в какие дни команда сможет служить";
      }
      const description = el("div",null,"method-description");
      description.append(el("h2",survey?"Опрос готовности":label),
        el("small",current.caption+" · "+monthTitle(month)+" · участников "+info.count));
      if (survey) description.append(el("b",poll?.open?"Идёт опрос":"Ручной запуск"),
        el("small","Продолжительность · "+info.duration+" дн."));
      detail.replaceChildren(group(description,
        row("Настройки опроса","Продолжительность · "+info.duration+" дн.",url("editor",{panel:"poll"})),
        row("Тексты и вид отправки","Общие настройки служения",url("editor",{panel:"settings"}))));
      submit.dataset.action = action;
      submit.textContent = {launch:"Предпросмотр опроса",close:"Проверить ответы",calculate:"Предпросмотр графика",excel:"Проверить файл Excel"}[action];
    }
    if(poll?.open) addMethod("poll","Остановить опрос","Проверить ответы","close");
    if(info.can_launch && month===catalog.months[1]) addMethod("poll","Запустить сейчас","Опрос в Telegram · "+info.duration+" дн.","launch");
    addMethod("auto",poll?"Предварительный график по ответам":"Авто · рассчитать график","Проверить расчёт перед сохранением","calculate");
    addMethod("cloud","Загрузить с Яндекс Диска","Проверить файл Excel","excel");
  } else {
    if(catalog.posters && enabled.some(s=>s.id==="assembly"))main.append(group(row("Афиша","Расписание и план чтения",url("poster"))));
    main.append(tiles(
      ["stack","Задачи","Назначения и связи",url("tasks")],
      ["send","Напоминания",reminders,url("reminders")],
      ["gear","Настройки","Чаты и шаблоны",url("settings")],
      ["info","Справка","Как работать с графиком",()=>open("Как подготовить график",
        ...[["Выберите месяц","Нажмите на месяц в графике и выберите нужный период."],
          ["Подготовьте черновик","По опросу, автоматически, из файла или вручную на основе утверждённого графика."],
          ["Проверьте назначения","Откройте место для замены. Проверьте свободные места, даты и нагрузку."],
          ["Утвердите и решите, что публиковать","Утверждение и отправка в чаты подтверждаются отдельно."]].map(([title,hint],i)=>{
            const step=el("section",null,"info-panel");
            step.append(el("b",(i+1)+". "+title),el("small",hint));
            return step;
          }),primary("К графику",()=>location.assign(url("editor"))))]),
      el("h2","Планирование"),el("p",monthTitle(month)+" · "+state),
      group(row("Сформировать график","Опрос, авто или Яндекс Диск",url("form")),
        row("Информация и параметры","История, сводка, тексты и публикация",url("editor",{panel:"settings"}))));
    const actions = [row("Архив черновиков", "Версий за месяц · " + archive.length, archiveHistory)];
    if (info.draft) actions.push(row("Архивировать черновик","Убрать из работы и сохранить в архиве",()=>preview("archive")));
    main.append(group(...actions));
    if (info.draft && query.get("panel")==="archive") actions[1].click();
  }
  if(catalog.journal) main.append(journal());
})();

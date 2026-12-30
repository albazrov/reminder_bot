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
  const sid = current.id;
  const month = catalog.months.includes(query.get("month")) ? query.get("month") : catalog.months[0];
  const page = query.get("page") || (enabled.length === 1 ? "more" : "services");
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
    a.href = url(target);
    if (target === here || (main && target === (page === "services" ? page : "more"))) a.setAttribute("aria-current","page");
    nav.append(a);
  }
  nav.addEventListener("click", e => {
    const editing = here === "team" ? changes.length || !document.getElementById("create").hidden :
      here === "editor" ? operations.length || preferenceGuard : modal?.open;
    const pending = here === "team" ? window.document.getElementById("refresh").disabled :
      here === "editor" ? request : busy;
    if (pending || (editing && !confirm("Выйти без сохранения изменений?"))) e.preventDefault();
  });
  document.body.prepend(nav);
  if (!main) return;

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
  const months = catalog.months.map(m=>[m,new Date(m+"-01T12:00:00Z").toLocaleDateString("ru-RU",{month:"long",year:"numeric"})]);
  const choose = field("Месяц","select",month,months);
  choose.controlNode.onchange = () => location.assign(url(page,{month:value(choose)}));
  const hero = el("div",null,"hero");
  main.replaceChildren(hero);
  if (page === "services") {
    hero.append(el("h1","Служения"),choose);
    main.append(group(...catalog.services.map(s => row(s.caption, s.enabled ? "График и команда" : "Служение выключено",
      url(s.enabled ? "editor" : "team",{service:s.id})))));
    return;
  }
  hero.append(el("small",current.caption),el("h1",({tasks:"Задачи",reminders:"Напоминания",form:"Формирование графика"})[page] || "Ещё"),choose);
  if (!current.enabled) { main.append(el("p","Служение выключено.")); return; }
  let info;
  try { info = await api({action:"info"}); } catch (e) { fail(e); return; }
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
    main.append(group(...info.tasks.map(t=>row(t.caption,"Мест · "+t.people_needed+(t.people_max!==t.people_needed?"–"+t.people_max:"")+" · назначено "+t.count,()=>editTask(t),t.enabled))));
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
    if(poll?.open) main.append(el("p","Опрос идёт до "+new Date(poll.deadline).toLocaleString("ru-RU",{timeZone:"Europe/Moscow"})+" МСК · ответили "+poll.answered+" из "+info.count,"warn"));
    main.append(group(row("Настройки опроса","Продолжительность · "+info.duration+" дн.",url("editor",{panel:"poll"})),
      row("Тексты и вид отправки","Общие настройки служения",url("editor",{panel:"settings"}))));
    if(poll?.open) main.append(button("Остановить опрос",()=>preview("close")));
    if(info.can_launch && month===catalog.months[1]) main.append(button("Запустить сейчас",()=>preview("launch")));
    main.append(primary(poll?"Предварительный график по ответам":"Авто · рассчитать график",()=>preview("calculate")),
      button("Загрузить с Яндекс Диска",()=>preview("excel")));
  } else {
    main.append(group(row("Задачи","Состав, связи и дни",url("tasks")),
      row("Напоминания","Общие и личные",url("reminders")),row("Сформировать график","Опрос, авто, Яндекс Диск",url("form")),
      row("Параметры графика","История, сводка, публикация",url("editor",{panel:"settings"}))));
    const actions = [row("Архив черновиков", "Версий за месяц · " + archive.length, archiveHistory)];
    if (info.draft) actions.push(row("Архивировать черновик","Убрать из работы и сохранить в архиве",()=>preview("archive")));
    main.append(group(...actions));
  }
  if(catalog.journal) main.append(row("Журнал напоминаний","История и ближайшие 7 дней","./?"+new URLSearchParams({service:sid,month})));
})();

"use strict";

const tg = window.Telegram?.WebApp;
const query = new URLSearchParams(location.search);
const hasMiniApp = Boolean(document.querySelector("script[data-mini-app]"));
const teamEnabled = hasMiniApp && query.get("team") === "1";
const service = query.get("service");
const month = query.get("month");
const expires = (Number(new URLSearchParams(tg?.initData).get("auth_date")) + 3600) * 1000;
const mobile = matchMedia("(max-width: 760px)");
const byId = id => document.getElementById(id);
const modal = byId("modal");
const drawer = byId("drawer");
const footer = document.querySelector("footer");
const palette = new Map();
const assignmentNodes = new Map();
const slotNodes = new Map();
const shownDateHints = new Set();
let hintsContext;
let initialPanel = query.get("panel");
const parentPage = hasMiniApp && ["form","settings","more"].includes(query.get("from")) ? query.get("from") : null;
function returnToParent() {
  if (!parentPage || formDrafts.size || publicationDraft.version || operations.length) return closeModal();
  location.assign("app?"+new URLSearchParams({page:parentPage,service,month}));
}
let mostDaysFirst = true;
let plan;
let operations = [];
let people;
let request;
let locked = false;
let expiryTimer;
let preferenceGuard;
const formDrafts = new Map();
let publicationDraft = {extra: "", after: false};

function el(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

function button(label, action, className = "") {
  const node = el("button", label, className);
  node.type = "button";
  node.addEventListener("click", () => {
    if (!request && active()) action();
  });
  return node;
}

function actions(...items) {
  const row = el("div", "", "actions");
  row.append(...items);
  return row;
}

function closeButton(action) {
  const close = button("×", action, "link close");
  close.setAttribute("aria-label", "Закрыть");
  return close;
}

// Both the footer and the header use the same return action, including dirty-form guards.
function backButton(label, action, className = "") {
  const control = button(label, action, className);
  control.returnAction = action;
  return control;
}

function returnAction(nodes) {
  for (const node of nodes) {
    if (node.returnAction) return node.returnAction;
    const nested = node.children && returnAction(node.children);
    if (nested) return nested;
  }
}

function snapshotDialog() {
  const nodes = [...modal.childNodes];
  const scroll = modal.scrollTop;
  const guard = preferenceGuard;
  const focus = document.activeElement;
  return () => {
    modal.replaceChildren(...nodes);
    preferenceGuard = guard;
    if (!modal.open) modal.showModal();
    if (focus && modal.contains(focus)) focus.focus({preventScroll: true});
    modal.scrollTop = scroll;
  };
}

function dismissDialog() {
  (returnAction(modal.childNodes) || closeModal)();
}

function closeModal() {
  if (preferenceGuard) return leavePreference(closeModal);
  modal.close();
  modal.replaceChildren();
}

function dialog(title, ...items) {
  preferenceGuard = null;
  const row = el("div", "", "row dialog-title");
  const heading = el("h2", title);
  heading.id = "modal-heading";
  const close = closeButton(dismissDialog);
  row.append(heading, close);
  modal.replaceChildren(row, ...items);
  if (!modal.open) modal.showModal();
  else close.focus({preventScroll: true});
  modal.scrollTop = 0;
}

function lock() {
  locked = true;
  formDrafts.clear();
  publicationDraft = {extra: "", after: false};
  request?.abort();
  clearTimeout(expiryTimer);
  operations = [];
  plan = people = null;
  assignmentNodes.clear();
  slotNodes.clear();
  preferenceGuard = null;
  modal.replaceChildren();
  drawer.replaceChildren();
  footer.replaceChildren();
  document.body.replaceChildren();
  const main = el("main");
  main.append(el("h1", "Редактор графика"),
    el("p", expires > 0 && expires <= Date.now()
      ? "Сеанс завершён через 60 минут. Откройте приложение заново из личного чата с ботом."
      : "Доступ закрыт. Откройте редактор заново из личного чата с ботом и проверьте права администратора служения."));
  document.body.append(main);
}

function active() {
  if (locked) return false;
  if (!tg?.initData || !service || !/^\d{4}-(0[1-9]|1[0-2])$/.test(month) || !(expires > Date.now())) {
    lock();
    return false;
  }
  clearTimeout(expiryTimer);
  expiryTimer = setTimeout(active, Math.min(3600000, expires - Date.now()));
  return true;
}

async function post(payload, signal, endpoint = "editor-api") {
  const response = await fetch(endpoint, {
    method: "POST", cache: "no-store", credentials: "omit", redirect: "error", signal,
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({init_data: tg.initData, service, month, payload}),
  });
  if ([401, 403].includes(response.status)) {
    lock();
    return;
  }
  if (!response.ok) {
    const error = new Error();
    error.status = response.status;
    if (response.status === 400 || endpoint === "team-api" && response.status === 409) {
      // Only a validation message prepared by the editor API can be shown here.
      error.validation = (await response.json().catch(() => ({}))).error;
    }
    throw error;
  }
  return response.json();
}

// A response is always tied to one immutable list of unsaved operations.
async function run(payload, accept, endpoint = "editor-api") {
  if (request || !active()) return;
  request = new AbortController();
  const timeout = setTimeout(() => request?.abort(), 30000);
  const controls = [document.querySelector("header"), byId("workspace"), footer, drawer, modal];
  for (const control of controls) control.inert = true;
  document.body.setAttribute("aria-busy", "true");
  try {
    const result = await post(payload, request.signal, endpoint);
    if (active()) await accept(result, request.signal);
  } catch (error) {
    if (!active()) return;
    if (error.status === 409 && preferenceGuard && endpoint === "editor-api") {
      error.validation = "Настройки или график изменились. Ваш ввод остался в форме. Скопируйте нужные правки и обновите график.";
    } else if (error.status === 409 && endpoint === "editor-api") {
      try {
        const fresh = await post({action: "load"}, request.signal);
        if (active()) conflict(fresh);
        return;
      } catch {
        if (!active()) return;
      }
    }
    const message = error.validation || (payload.action === "publication_send"
      ? "Результат отправки неизвестен. Проверьте чаты и обновите график перед повтором."
      : payload.action === "picture"
      ? "Не удалось показать картинку. Обновите график и попробуйте ещё раз."
      : endpoint === "team-api" && payload.action === "create"
      ? "Не удалось подтвердить запись. Перед повтором обновите график и проверьте состав команды."
      : error.status === 413
      ? "Слишком много правок за один раз. Отмените последние шаги и сохраните часть изменений."
      : "Не удалось получить ответ от бота. Проверьте соединение и обновите график, чтобы увидеть сохранённые изменения.");
    if (!plan) {
      byId("loading").textContent = message;
      byId("refresh").hidden = false;
    } else {
      const area = modal.open ? modal : drawer.open ? drawer : byId("dock");
      area.querySelector("[role=alert]")?.remove();
      const alert = el("p", message, "error");
      alert.setAttribute("role", "alert");
      if (area === byId("dock") && (mobile.matches || area.hidden)) {
        dialog("Не удалось применить изменения", alert, button("Вернуться", closeModal));
      } else {
        area.prepend(alert);
        alert.scrollIntoView({block: "nearest"});
      }
    }
  } finally {
    clearTimeout(timeout);
    request = null;
    document.body.removeAttribute("aria-busy");
    for (const control of controls) control.inert = false;
  }
}

function monthName() {
  return new Date(month + "-01T12:00:00Z").toLocaleDateString("ru-RU", {
    month: "long", year: "numeric", timeZone: "UTC",
  }).replace(/\s*г\.$/, "");
}

const shortMonths = ["янв", "фев", "мар", "апр", "мае", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];

function monthLabel(offset) {
  const first = new Date(month + "-01T00:00:00Z");
  first.setUTCMonth(first.getUTCMonth() + offset);
  const value = first.toLocaleDateString("ru-RU", {month: "long", timeZone: "UTC"});
  return value[0].toLocaleUpperCase("ru") + value.slice(1);
}

function datesFor(key, previous = false, snapshot = plan) {
  const source = previous ? snapshot.previous_dates : snapshot.current_dates;
  const list = source && Object.hasOwn(source, key) ? source[key] : [];
  return [...new Set(list)].sort();
}

function dateHints(key, snapshot = plan, task = "") {
  const previous = datesFor(key, true, snapshot).map(date).join(", ");
  const current = datesFor(key, false, snapshot).map(date).join(", ");
  const hints = el("span", "", "hints");
  const history = snapshot.people.find(p => p.key === key)?.task_history?.[task];
  if (history?.length) hints.append(el("small", "На задаче · " + history.map(date).join(", ")));
  hints.append(el("small", "Ранее: " + (snapshot.previous_dates == null ? "Нет данных" : previous || "—")),
    el("small", "В " + shortMonths[Number(month.slice(5)) - 1] + ": " + (current || "—")));
  return hints;
}

function daysLabel(count) {
  const suffix = count % 100 >= 11 && count % 100 <= 14 ? "дней"
    : count % 10 === 1 ? "день" : [2, 3, 4].includes(count % 10) ? "дня" : "дней";
  return count + " " + suffix;
}

function intervals(previous, current) {
  const days = [...new Set([...previous, ...current])].sort();
  return days.slice(1).map((day, i) => {
    const gap = (Date.parse(day) - Date.parse(days[i])) / 604800000;
    return date(days[i]) + "–" + date(day) + " · " +
      gap.toLocaleString("ru-RU", {maximumFractionDigits: 1}) + " нед.";
  });
}

function workKey(key, day) {
  return JSON.stringify([key, day]);
}

function focusAssignment(key, day) {
  const targets = assignmentNodes.get(workKey(key, day));
  if (!targets?.length) return;
  closeModal();
  document.querySelectorAll(".located").forEach(node => node.classList.remove("located"));
  for (const target of targets) target.classList.add("located");
  targets[0].focus({preventScroll: true});
  targets[0].scrollIntoView({block: "center"});
}

function workload() {
  const sort = el("select");
  sort.setAttribute("aria-label", "Порядок по числу дней в выбранном месяце");
  sort.append(new Option("Больше дней сначала", "desc"), new Option("Меньше дней сначала", "asc"));
  sort.value = mostDaysFirst ? "desc" : "asc";
  const list = el("div", "", "work-list");
  const first = monthLabel(-1), second = monthLabel(0);
  const rows = plan.people.map(({key, name, in_roster}) => ({
    key, name, in_roster, previous: datesFor(key, true), current: datesFor(key),
  })).filter(item => item.in_roster !== false || item.previous.length || item.current.length);
  function show() {
    list.replaceChildren();
    rows.sort((a, b) => (mostDaysFirst ? -1 : 1) * (a.current.length - b.current.length) ||
      a.name.localeCompare(b.name, "ru"));
    for (const {key, name, previous, current} of rows) {
      const card = el("section", "", "panel workload");
      const title = el("div", "", "row");
      title.append(initialsBadge(name),el("b", name), el("span", daysLabel(current.length), "tag ok"));
      const dates = el("div", "", "date-list");
      for (const day of current) {
        if (assignmentNodes.has(workKey(key, day))) {
          const link = button(date(day), () => focusAssignment(key, day));
          link.setAttribute("aria-label", name + " · " + date(day) + " · к назначению");
          dates.append(link);
        } else dates.append(el("span", date(day)));
      }
      if (!current.length) dates.append(el("span", "Нет назначений", "sub"));
      const weeks = intervals(previous, current);
      card.append(title, el("small", first),
        el("span", plan.previous_dates == null ? "Нет данных" : previous.map(date).join(" · ") || "Нет назначений"),
        el("small", second), dates, el("small", "Интервалы"), el("span", weeks.join("\n") || "Нет данных", "note"));
      list.append(card);
    }
    if (!rows.length) list.append(el("p", "Нет данных о назначениях за этот месяц.", "sub"));
  }
  sort.addEventListener("change", () => { mostDaysFirst = sort.value === "desc"; show(); });
  show();
  dialog("Сводка по команде", el("h3", plan.service.name+" · "+monthName()), sort,
    segmentsFor(sort,"Порядок",[["desc","Сначала больше"],["asc","Сначала меньше"]]),
    el("p", "Нажмите дату выбранного месяца, чтобы найти назначение. Две задачи в один день считаются одним днём.", "sub"),
    list, actions(backButton("К параметрам", settings, "wide")));
}

function journal() {
  const list = el("ol", "", "journal");
  const more = button("Показать ещё", () => page(next), "wide");
  let next;
  function page(before) {
    run({action: "history", before}, result => {
      if (!before) {
        const source = {auto: "Авто", excel: "Яндекс Диск", poll: "Опрос"}[plan.source];
        dialog("История · " + monthName(),
          el("p", (source ? "Источник · " + source + ". " : "") + "Только сохранённые события.", "sub"),
          list, more, backButton("К параметрам", settings, "wide"));
      }
      for (const event of result.items) {
        const item = el("li");
        item.append(el("b", event.title), el("small", [event.time, event.author || "Автор неизвестен"].filter(Boolean).join(" · ")));
        for (const detail of event.details || []) item.append(el("p", detail));
        list.append(item);
      }
      if (!list.childElementCount) list.append(el("li", "История пока пуста.", "sub"));
      next = result.next;
      more.hidden = !next;
    });
  }
  page(0);
}

async function picture({png, source, caption}, resume = null) {
  const bytes = Uint8Array.from(atob(png), char => char.charCodeAt(0));
  const blob = new Blob([bytes], {type: "image/png"});
  const bitmap = await createImageBitmap(blob);
  try {
    if (!active()) return;
    const canvas = el("canvas");
    canvas.width = bitmap.width;
    canvas.height = bitmap.height;
    canvas.getContext("2d").drawImage(bitmap, 0, 0);
    canvas.setAttribute("aria-label", "График · " + plan.service.name + " · " + monthName());
    const viewport = el("div", "", "picture");
    viewport.append(canvas);
    const zoom = button("Увеличить", () => {
      zoom.textContent = canvas.classList.toggle("zoomed") ? "Уместить" : "Увеличить";
    });
    if (typeof resume === "function") {
      dialog("Пример отправки", el("p", source, "sub"), viewport, el("p", caption, "note"),
        actions(backButton("К настройкам", resume), zoom));
      return;
    }
    dialog("Картинка · " + monthName(),
      el("p", (plan.status === "draft" ? "Сохранённый черновик." : "Утверждённый график.") +
        (operations.length ? " Несохранённые правки не показаны." : "") + " В чаты ничего не отправлено.",
      operations.length ? "warn" : "sub"), actions(backButton("К параметрам", settings), zoom), viewport);
  } finally {
    bitmap.close();
  }
}
function transferNames(item, field) {
  return item[field].map(key => {
    const bounds = item[field + "_windows"]?.[key];
    const day = item[field + "_dates"]?.[key];
    const period = Array.isArray(bounds) ? bounds.map(date).join("–") :
      typeof day === "string" ? date(day) : "";
    return nameOf(key) + (period ? " (" + period + ")" : "");
  }).join(", ") || "Нет назначений";
}

const date = day => day.slice(8) + "." + day.slice(5, 7);
const assignments = (slots, day, task) => slots?.[day]?.[task]?.filter(key => key != null) ?? [];
const nameOf = key => people.get(key)?.name || "Участник вне состава";
const names = keys => keys.map(nameOf).join(", ") || "Нет назначений";
function actual(day, task, snapshot = plan) {
  const period = snapshot.days?.[day]?.[task];
  return !period || period === date(day) ? "вс " + date(day) : period;
}
const common = () => (plan.template || "").replace(/\{(service_name|month)\}/g,
  (_, field) => field === "month" ? monthName() : plan.service.name);

function note() {
  const box = el("div", "", "pad");
  box.append(el("b", "Общее сообщение"), el("p", common() || "Не добавлено", "note"));
  return box;
}

function publication() {
  const line = el("div");
  for (const [channel, label] of [["telegram", "Telegram"], ["max", "MAX"]]) {
    const status = plan.publication?.[channel];
    if (status) line.append(el("p", label + " · " + status));
  }
  if (!line.childElementCount) {
    line.append(el("p", "Чаты не назначены. Настройте чат служения в Telegram или MAX через бота."));
  }
  return line;
}

function comparison(day, task, before, after, from, to, format) {
  const different = from && to && from !== to;
  const left = format(before) + (different ? " (" + from + ")" : "");
  const right = format(after) + (different ? " (" + to + ")" : "");
  return el("p", date(day) + " · " + task + " — " + left + " → " + right);
}

function reviewAssignments() {
  const log = el("div", "", "logs review-days");
  const groups = new Map();
  function addLine(day, line) {
    if (!hasMiniApp) return log.append(line);
    if (!groups.has(day)) {
      const card = el("div", "", "review-day");
      card.append(el("b",new Date(day+"T12:00:00Z").toLocaleDateString("ru-RU", {
        day:"numeric",month:"long",timeZone:"UTC",
      })));
      groups.set(day, card);
      log.append(card);
    }
    groups.get(day).append(line);
  }
  if (assemblyMode()) {
    for (const day of plan.dates) {
      for (const role of plan.tasks) {
        if (role.skip_dates?.includes(day)) continue;
        const row = el("div", "", "programme-row");
        const keys = assignments(plan.slots, day, role.name);
        const assigned = el("div");
        const fallback = plan.days?.[day]?.[role.name] || date(day);
        for (const key of keys) {
          const period = plan.person_periods?.[day]?.[role.name]?.[key] || fallback;
          const item = el("div");
          item.append(el("b", nameOf(key)));
          if (period !== date(day)) item.append(el("small", " · " + period));
          assigned.append(item);
        }
        if (!keys.length) assigned.append(el("small", fallback === date(day) ? "Свободно" : "Свободно · " + fallback));
        row.append(el("span",role.name), assigned);
        addLine(day,row);
      }
      addLine(day,programmeRows(plan,day,mainPart));
      if (plan.programme[day][secondPart].length) addLine(day,el("small",secondPart));
      addLine(day,programmeRows(plan,day,secondPart));
    }
    return [log];
  }
  if (!plan.has_approved) {
    for (const day of plan.dates) {
      for (const {name: task, skip_dates} of plan.tasks) {
        if (skip_dates?.includes(day)) {
          addLine(day,el("p",date(day)+" · "+task+" — Нет"));
          continue;
        }
        const keys = assignments(plan.slots, day, task);
        const groups = new Map();
        for (const key of keys) {
          const period = plan.person_periods?.[day]?.[task]?.[key] || plan.days?.[day]?.[task] || date(day);
          if (!groups.has(period)) groups.set(period, []);
          groups.get(period).push(key);
        }
        if (!keys.length) groups.set(plan.days?.[day]?.[task] || date(day), []);
        for (const [period, assigned] of groups) {
          addLine(day,el("p", period + " · " + task + " — " + (assigned.length ? names(assigned) : "Свободное место")));
        }
      }
    }
    return [el("b", "Назначения"), log];
  }
  for (const role of plan.tasks) {
    for (const day of plan.dates) {
      const omitted = !!role.skip_dates?.includes(day);
      if (omitted !== !!role.approved_skip_dates?.includes(day))
        addLine(day,el("p",date(day)+" · "+role.name+(omitted?" — Нет":" — Нужен ответственный")));
    }
  }
  if (!plan.changes.length && !log.children.length) log.append(el("p", "Назначения без изменений.", "sub"));
  for (const {day, task, before, after, before_period: from, after_period: to} of plan.changes) {
    const added = after.filter(key => !before.includes(key));
    const removed = before.filter(key => !after.includes(key));
    const previous = key => plan.approved_person_periods?.[day]?.[task]?.[key] || from || date(day);
    const current = key => plan.person_periods?.[day]?.[task]?.[key] || to || date(day);
    const prefix = period => period + " · " + task + " — ";
    const heading = periods => prefix(periods.size === 1 ? periods.values().next().value : date(day));
    const label = (keys, period, periods) => keys.map(key =>
      nameOf(key) + (periods.size > 1 ? " (" + period(key) + ")" : "")
    ).join(", ");
    if (added.length || removed.length) {
      const periods = new Set([...removed.map(previous), ...added.map(current)]);
      const line = el("p", heading(periods));
      if (added.length === 1 && removed.length === 1) {
        line.append(el("strong", label(added, current, periods)), " - вместо: " + label(removed, previous, periods));
      } else {
        if (added.length) line.append("Добавлено: ", el("strong", label(added, current, periods)));
        if (removed.length) line.append((added.length ? ". " : "") + "Снято: " + label(removed, previous, periods));
      }
      addLine(day,line);
    }
    const oldOrder = before.filter(key => after.includes(key));
    const newOrder = after.filter(key => before.includes(key));
    for (const key of newOrder) {
      if (previous(key) === current(key)) continue;
      addLine(day,el("p", prefix(current(key)) + nameOf(key) + " · вместо " + previous(key)));
    }
    if (newOrder.some((key, index) => key !== oldOrder[index])) {
      const periods = new Set(after.map(current));
      addLine(day,el("p", heading(periods) + "Новый порядок: " + label(after, current, periods)));
    }
  }
  return [el("b", "Изменения к действующему графику"), log];
}

function issueLine(text, style) {
  const line = el("p", "", style);
  const prefix = text.match(/^(?:⚠️? )?(?:\d{4}-\d{2}-\d{2} · [^:]+:(?: (?:у )?«[^»]+»)?|\d{2}\.\d{2} · .+?(?= не входит в смену| назначен| · |$)|У «[^»]+»)/u);
  if (!prefix) line.textContent = text;
  else line.append(el("strong", prefix[0]), text.slice(prefix[0].length));
  return line;
}

function checks() {
  const log = el("div", "", "logs review-alerts");
  for (const error of plan.errors) log.append(issueLine(error, "error"));
  for (const warning of plan.warnings) log.append(issueLine(warning, "warn"));
  return log;
}

function conflict(fresh) {
  const changes = [];
  const allPeople = new Map([...people, ...fresh.people.map(person => [person.key, person])]);
  const list = keys => keys.map(key => allPeople.get(key)?.name || "Участник вне состава").join(", ") || "—";
  for (const day of new Set([...plan.dates, ...fresh.dates])) {
    const tasks = new Set([...Object.keys(plan.slots[day] || {}), ...Object.keys(fresh.slots[day] || {})]);
    for (const task of tasks) {
      const before = assignments(plan.slots, day, task);
      const after = assignments(fresh.slots, day, task);
      const from = plan.days?.[day]?.[task], to = fresh.days?.[day]?.[task];
      if (JSON.stringify(before) !== JSON.stringify(after) || (from !== to && before.length)) {
        changes.push(comparison(day, task, before, after, from, to, list));
      }
    }
  }
  if (fresh.template !== plan.template) changes.push(el("p", "Изменилось общее сообщение служения."));
  dialog("График изменился", el("p", "Ваш вариант → текущий вариант в боте."),
    ...changes, el("p", "Обновление заменит несохранённые правки данными из бота.", "warn"),
    actions(button("Вернуться", closeModal), button("Обновить график", () => install(fresh), "primary")));
}

function install(result, pending = [], message = "") {
  if (plan && result.tasks) {
    const accents = new Map(plan.tasks.map(role => [role.name, role.color]));
    for (const role of result.tasks) role.color ??= accents.get(role.name);
  }
  plan = result;
  people = new Map(plan.people.map(person => [person.key, person]));
  operations = pending;
  closeModal();
  clearSelection();
  render(message);
}

function change(op) {
  const pending = [...operations, op];
  run({action: "preview", version: plan.version, operations: pending}, result => {
    const added = result.warnings.filter(item => !plan.warnings.includes(item));
    const note = op.new_person && qualificationNote(op.new_person, op.task);
    if ((added.length || note) && op.op !== "remove") {
      dialog("Проверить назначение", ...added.map(item => issueLine(item, "warn")), ...(note ? [note] : []),
        actions(backButton("Назад", closeModal), button("Принять изменения", () => install(result, pending), "primary")));
    } else {
      install(result, pending);
    }
  });
}

function undo() {
  const pending = operations.slice(0, -1);
  run({action: "preview", version: plan.version, operations: pending}, result => install(result, pending));
}

function template(saved) {
  const parent = modal.open ? snapshotDialog() : closeModal;
  const label = el("label", "Текст шаблона");
  const text = el("textarea");
  text.maxLength = 800;
  const draft = formDrafts.get("common");
  text.value = (draft && draft.initial === plan.template ? draft.value : plan.template) ?? "";
  label.append(text);
  dialog("Общее сообщение", el("p", "Для всех месяцев служения «" + plan.service.name +
    "». Появится после заголовка в Telegram и MAX."), label,
    el("small", "Поля — {service_name} и {month}. Очистите поле, чтобы убрать общий текст."),
    el("p", "Изменятся только следующие публикации. Старые сообщения и черновик сохранятся.", "warn"),
    actions(backButton("Назад", () => {
      if (text.value === (plan.template ?? "")) formDrafts.delete("common");
      else formDrafts.set("common", {value: text.value, initial: plan.template});
      parent();
    }), button("Сохранить шаблон", () => {
      run({action: "template", template: text.value.trim(), version: plan.version}, result => {
        formDrafts.delete("common");
        install({...plan, template: result.template, version: result.version}, operations,
          "Шаблон сохранён для всех месяцев. Черновик не изменён.");
        if (typeof saved === "function") saved();
      });
    }, "primary")));
}

function transfer() {
  const parent = modal.open ? snapshotDialog() : closeModal;
  const scope = el("select");
  scope.append(new Option("За весь месяц", ""));
  for (const day of new Set(plan.transfers.map(item => item.day))) scope.append(new Option(date(day), day));
  const label = el("label", "Перенести замены");
  label.append(scope);
  const rows = el("div");
  let blocked;
  const apply = button("Перенести", () => {
    const op = {op: "transfer", choices: {}};
    if (scope.value) op.day = scope.value;
    for (const choice of rows.querySelectorAll("select")) op.choices[choice.dataset.id] = choice.value;
    change(op);
  }, "primary");
  function list() {
    rows.replaceChildren();
    blocked = false;
    for (const item of plan.transfers) {
      if (scope.value && item.day !== scope.value) continue;
      rows.append(el("b", date(item.day) + " · " + item.task));
      if (!item.error) rows.append(el("p", names(item.original) + " → " + transferNames(item, "proposed")));
      if (item.error) {
        rows.append(el("p", item.error, "error"));
        if (!item.conflict) blocked = true;
      }
      if (item.conflict) {
        const choice = el("select");
        choice.dataset.id = item.id;
        choice.append(new Option("Выберите вариант", ""), new Option("Оставить — " + transferNames(item, "current"), "keep"));
        if (!item.error) choice.append(new Option("Заменить — " + transferNames(item, "proposed"), "replace"));
        const field = el("label", "В черновике другие назначения");
        field.append(choice);
        rows.append(field);
      }
    }
    update();
  }
  function update() {
    apply.disabled = blocked || [...rows.querySelectorAll("select")].some(choice => !choice.value);
  }
  rows.addEventListener("change", update);
  scope.addEventListener("change", list);
  list();
  dialog("Замены в действующем графике", label, rows, actions(backButton("Назад", parent), apply));
}

function clearSelection() {
  drawer.close();
  drawer.replaceChildren();
  document.querySelector(".chosen")?.classList.remove("chosen");
  const dock = byId("dock");
  const help = el("section", "", "panel pad");
  const draft = plan.status === "draft";
  help.append(el("div", "Редактор", "label"), el("h2", draft ? "Выберите имя" : "График утверждён"),
    el("p", draft ? "Нажмите на имя для замены или обмена. Кнопка «+» добавляет человека к задаче."
      : plan.read_only ? "График доступен для просмотра. Дождитесь завершения нового опроса."
      : "Создайте черновик, чтобы изменить назначения. Действующий график останется прежним."));
  dock.replaceChildren(help);
  dock.hidden = plan.status === "empty";
}

function personPeriod(snapshot, day, task, key) {
  const period = snapshot.person_periods?.[day]?.[task]?.[key];
  return period === date(day) ? "вс " + period : period || actual(day, task, snapshot);
}

function swap(day, task, person, selected) {
  const other = el("select");
  const pairs = [];
  const current = assignments(plan.slots, day, task);
  const roles = plan.tasks.filter(role => role.enabled !== false);
  for (const other_day of plan.dates) {
    for (const {name: other_task} of roles) {
      if (other_day === day && other_task === task) continue;
      const assigned = assignments(plan.slots, other_day, other_task);
      if (assigned.includes(person)) continue;
      for (const other_person of assigned) {
        if (selected && other_person !== selected) continue;
        if (current.includes(other_person) || !people.get(other_person)?.in_roster) continue;
        const pair = {day, task, person, other_day, other_person};
        pairs.push(other_task === task ? {...pair, op: "swap"} :
          {...pair, op: "swap_tasks", other_task, confirm_cross_task: true});
      }
    }
  }
  const title = "Обмен · " + task;
  if (!pairs.length || !people.get(person)?.in_roster || !roles.some(role => role.name === task)) {
    const reason = selected ? "Нет подходящего назначения для обмена с выбранным участником. Можно выбрать «Заменить»."
      : "Нет подходящих назначений для обмена.";
    dialog(title, el("p", reason), backButton("Назад", closeModal));
    return;
  }
  const same = preferenceCheck("Только эта задача в другие дни", false);
  const field = el("label", "Выберите встречное назначение");
  field.append(other);
  const review = el("div");
  let prepared;
  const confirm = button("Подтвердить обмен", () => {
    if (prepared && prepared.pair === pairs[other.value]) install(prepared.result, prepared.pending);
  }, "primary");
  function show() {
    modal.querySelector("[role=alert]")?.remove();
    prepared = null;
    confirm.disabled = true;
    const pair = other.value === "" ? null : pairs[other.value];
    if (!pair) {
      review.replaceChildren(el("p", "В другие дни по этой задаче нет подходящих назначений. Снимите отметку, чтобы увидеть другие задачи.", "sub"));
      return;
    }
    const {other_day, other_task = task, other_person} = pair;
    const pending = [...operations, pair];
    review.replaceChildren(el("p", "Проверяем назначения…", "sub"));
    run({action: "preview", version: plan.version, operations: pending}, result => {
      if (!modal.open || !review.isConnected || pair !== pairs[other.value]) return;
      const before = nameOf(person) + " («" + task + "», " + personPeriod(plan, day, task, person) + ") ↔ " +
        nameOf(other_person) + " («" + other_task + "», " + personPeriod(plan, other_day, other_task, other_person) + ")";
      review.replaceChildren(el("p", task !== other_task
        ? "⚠️ Обмен между задачами. " + before + ". Подтвердите перестановку." : before,
        task !== other_task ? "warn" : "sub"),
        el("strong", "После обмена"),
        el("p", personPeriod(result, day, task, other_person) + " · " + task + " — " + nameOf(other_person)),
        el("p", personPeriod(result, other_day, other_task, person) + " · " + other_task + " — " + nameOf(person)));
      for (const warning of result.warnings) {
        if (!plan.warnings.includes(warning)) review.append(el("p", warning, "warn"));
      }
      if (task !== other_task) {
        for (const note of [qualificationNote(other_person, task), qualificationNote(person, other_task)]) {
          if (note) review.append(note);
        }
      }
      prepared = {result, pending, pair};
      confirm.disabled = false;
    }).finally(() => {
      if (!prepared && review.isConnected) review.replaceChildren(button("Повторить проверку", show));
    });
  }
  function filter() {
    const previous = other.value;
    const options = [];
    pairs.forEach(({other_day, other_task = task, other_person}, index) => {
      if (same.input.checked && other_task !== task) return;
      const label = personPeriod(plan, other_day, other_task, other_person) + " · " +
        other_task + " · " + nameOf(other_person);
      options.push(new Option(label, String(index)));
    });
    other.replaceChildren(...options);
    other.value = options.find(option => option.value === previous)?.value ?? options[0]?.value ?? "";
    field.hidden = options.length < 2;
    confirm.hidden = !options.length;
    show();
  }
  same.input.addEventListener("change", filter);
  other.addEventListener("change", show);
  dialog(title, el("p", nameOf(person) + " · " + personPeriod(plan, day, task, person)),
    same.field, field, review, el("p", "Остальные задачи сохранятся.", "sub"),
    actions(backButton("Назад", closeModal), confirm));
  filter();
}

function canLeaveForms() {
  return !(publicationDraft.version || formDrafts.size) ||
    window.confirm("Выйти без сохранения данных отложенных форм?");
}

function openTeam(member) {
  if (operations.length) {
    dialog("Сохраните изменения", el("p", "Перед переходом в команду сохраните черновик или отмените правки."),
      button("К графику", closeModal, "wide"));
    return;
  }
  if (!canLeaveForms()) return;
  try {
    const key = "editor:teamMember";
    if (member?.membership_id != null) {
      sessionStorage.setItem(key, JSON.stringify({service, month, membership_id: member.membership_id}));
    } else {
      sessionStorage.removeItem(key);
    }
  } catch {
    // Some WebViews disable session storage. The team directory is still available.
  }
  location.href = "team?" + new URLSearchParams({service, month, from: "editor"});
}

function qualificationNote(key, task) {
  const member = people.get(key);
  if (!member?.in_roster || member.tasks.includes(task)) return;
  const note = el("p", member.name + " · «" + task + "». Разовое назначение не изменит задачи участника. ");
  if (teamEnabled && !plan.scopes) {
    note.append("Постоянное назначение можно настроить в ",
      button("параметрах команды", () => openTeam(member), "link"), ".");
  }
  return note;
}

function candidateDetails(user, day, task) {
  const answer = user.answers_by_task?.[day]?.[task] || "Нет ответа";
  const info = user.in_roster === false ? "Вне состава" :
    user.tasks.includes(task) ? answer : "Нет в задаче · " + answer;
  const months = ["янв.", "февр.", "мар.", "апр.", "мае", "июне", "июле", "авг.", "сент.", "окт.", "нояб.", "дек."];
  const count = user.load;
  const times = count % 10 >= 2 && count % 10 <= 4 && !(count % 100 >= 12 && count % 100 <= 14)
    ? "раза" : "раз";
  return "(" + info + ") · в " + months[Number(plan.month.slice(5)) - 1] + " — " + count + " " + times;
}

function addMember(day, task, person) {
  const options = () => run({action: "create_options"}, result => memberForm(result, day, task, person), "team-api");
  if (!operations.length) return options();
  dialog("Сохранить правки?", el("p", "Добавление человека изменит состав служения. Сначала сохраните черновик. Утверждение и отправка не требуются."),
    actions(backButton("Назад", closeModal), button("Сохранить и продолжить", () => {
      run({action: "save", version: plan.version, operations}, async (result, signal) => {
        install(result, [], "Черновик сохранён.");
        const available = await post({action: "create_options"}, signal, "team-api");
        if (active()) memberForm(available, day, task, person);
      });
    }, "primary")));
}

function memberForm(options, day, task, person, afterCreate) {
  const parent = modal.open ? snapshotDialog() : closeModal;
  if (!options.tasks.length) {
    dialog("Добавить в служение", el("p", "В служении нет активных задач. Проверьте их в боте."),
      backButton("Назад", parent));
    return;
  }
  const draftKey = JSON.stringify(["member", day, task, person, Boolean(afterCreate)]);
  const draft = formDrafts.get(draftKey);
  const existing = options.existing || [];
  const matchingMembers = new Map();
  for (const item of existing) {
    const key = JSON.stringify([item.local_name, item.service_name, item.tasks]);
    if (!matchingMembers.has(key)) matchingMembers.set(key, []);
    matchingMembers.get(key).push(item);
  }
  for (const group of matchingMembers.values()) {
    group.forEach((item, i) => { item.caption = item.local_name + (group.length > 1 ? " · №" + (i + 1) : ""); });
  }
  const directory = el("div", "", "member-directory");
  const matches = el("div", "", "choices");
  const search = el("input");
  search.type = "search";
  search.placeholder = "Имя или служение";
  search.setAttribute("aria-label", search.placeholder);
  const normalized = value => Array.from(value, char => options.fold?.[char] ?? char.toLowerCase())
    .join("").replaceAll("ё", "е").replace(/[\s\u001c-\u001f\u0085]+/gu, " ").trim()
    .replaceAll("( ", "(").replaceAll(" )", ")");
  let source;
  const selected = el("div", "", "member-selected");
  function selectSource(item) {
    source = item;
    selected.replaceChildren(el("b", item.caption), el("p", item.service_name + " · " + item.tasks.join(", "), "sub"),
      button("Выбрать другого", () => selectMode(true), "link"));
    selected.hidden = false;
    short.hidden = roles.hidden = limitField.hidden = false;
    directory.hidden = true;
    submitExisting.hidden = false;
  }
  function filter() {
    matches.replaceChildren();
    for (const item of existing) {
      if (!normalized([item.local_name, item.service_name, ...item.tasks].join(" ")).includes(normalized(search.value))) continue;
      const choose = button(item.caption, () => selectSource(item), "wide");
      choose.append(el("small", item.service_name + " · " + item.tasks.join(", ")));
      matches.append(choose);
    }
    if (!matches.childElementCount) matches.append(el("p", "Подходящих участников нет.", "sub"));
  }
  search.addEventListener("input", filter);
  directory.append(search, matches);
  const name = el("input"), alias = el("input");
  name.type = alias.type = "text";
  name.autocomplete = alias.autocomplete = "off";
  name.maxLength = 80;
  alias.maxLength = 32;
  name.placeholder = "Например, Ирина Тихонова";
  alias.placeholder = "Если отличается от полного";
  const full = el("label", "Имя и фамилия"), short = el("label", "Имя в служении");
  full.append(name);
  short.append(alias);
  const roles = el("fieldset", "", "member-tasks");
  roles.append(el("legend", "Задачи в служении"));
  const items = options.tasks.map(value => {
    const box = el("input");
    box.type = "checkbox";
    box.value = value;
    box.checked = options.implicit || value === task;
    box.disabled = options.implicit;
    const label = el("label");
    label.append(box, value);
    roles.append(label);
    return box;
  });
  const limitField = el("label", "Лимит дней в месяц");
  const limit = el("select");
  limit.append(new Option("По служению", ""));
  for (let i = 1; i <= 5; i++) limit.append(new Option(daysLabel(i), String(i)));
  limitField.append(limit);
  const alert = el("p", "", "error");
  alert.setAttribute("role", "alert");
  alert.hidden = true;
  function submit(bind) {
    const payload = {action: "create", tasks: items.filter(item => item.checked).map(item => item.value)};
    if (options.issue_ids) payload.issue_ids = options.issue_ids.filter((id, i) => items[i].checked);
    if (source) Object.assign(payload, {source_membership_id: source.membership_id, revision: source.revision});
    else Object.assign(payload, {name: name.value.trim(), bind});
    const fullName = source?.local_name || payload.name;
    if (alias.value.trim()) payload.short_name = alias.value.trim();
    if (limit.value) payload.month_max = Number(limit.value);
    const error = !fullName ? "Укажите имя участника." :
      fullName.length > 32 && !payload.short_name ? "Укажите имя в служении длиной до 32 символов." :
      !payload.tasks.length ? "Выберите хотя бы одну задачу." : "";
    if (error) {
      alert.hidden = false;
      alert.textContent = error;
      alert.scrollIntoView({block: "nearest"});
      return;
    }
    alert.hidden = true;
    const back = snapshotDialog();
    const sameName = !source && (options.names || []).some(value => normalized(value) === normalized(fullName));
    const separate = el("input");
    separate.type = "checkbox";
    const warning = el("label", "", "warn");
    warning.append(separate, " В других служениях есть тёзки. Я проверил, это другой человек.");
    const confirm = button(source ? "Добавить" : "Записать", () => {
      if (sameName && !separate.checked) return;
      if (sameName) payload.separate = true;
      run(payload, (result, signal) => {
        formDrafts.delete(draftKey);
        return memberCreated(result, bind, day, task, person, signal, afterCreate);
      }, "team-api");
    }, "primary");
    confirm.disabled = sameName;
    separate.addEventListener("change", () => { confirm.disabled = !separate.checked; });
    dialog(source ? "Добавить в служение?" : "Записать нового?", el("h3", source?.caption || fullName),
      el("p", plan.service.name + " · " + payload.tasks.join(", ")),
      ...(payload.short_name ? [el("p", "Имя в служении · " + payload.short_name)] : []),
      el("p", payload.month_max ? "Лимит за месяц · " + daysLabel(payload.month_max) : "Лимит по служению"),
      ...(sameName ? [warning] : []),
      el("p", source ? "Запись в служении «" + source.service_name + "» останется без изменений." :
        bind ? "После записи откроется личный чат бота. Нажмите «Выбрать пользователя» и подтвердите аккаунт. Одноразовая ссылка действует 10 минут только для вас."
        : "Участник будет записан без Telegram. Привязка доступна позже в «Команде».", "sub"),
      actions(backButton("К форме", back), confirm));
  }
  const addNew = button("Записать нового", () => selectMode(false));
  const addExisting = button("Из служения", () => selectMode(true));
  const submitExisting = button("Проверить", () => submit(false), "wide primary");
  const prompt = el("p", "Привязать Telegram после записи?", "sub");
  const decision = actions(button("Привязать Telegram", () => submit(true), "primary"), button("Позже", () => submit(false)));
  function selectMode(other) {
    source = null;
    alias.value = limit.value = "";
    addNew.setAttribute("aria-pressed", String(!other));
    addExisting.setAttribute("aria-pressed", String(other));
    selected.hidden = submitExisting.hidden = alert.hidden = true;
    full.hidden = short.hidden = roles.hidden = limitField.hidden = prompt.hidden = decision.hidden = other;
    directory.hidden = !other;
    if (other) filter();
  }
  selectMode(false);
  if (draft && draft.version === plan.version && draft.roles === JSON.stringify(options.issue_ids || options.tasks)) {
    search.value = draft.search;
    name.value = draft.name;
    if (draft.other && existing.length) {
      selectMode(true);
      const current = existing.find(item => draft.sourceId != null && item.membership_id === draft.sourceId
        && item.revision === draft.revision);
      if (current) selectSource(current);
    }
    if (!draft.other || source) {
      alias.value = draft.alias;
      limit.value = draft.limit;
      items.forEach((item, index) => { item.checked = draft.checked[index]; });
    }
  }
  const leave = () => {
    formDrafts.set(draftKey, {version: plan.version, roles: JSON.stringify(options.issue_ids || options.tasks),
      name: name.value, alias: alias.value, limit: limit.value, search: search.value,
      sourceId: source?.membership_id, revision: source?.revision,
      checked: items.map(item => item.checked), other: full.hidden});
    parent();
  };
  dialog("Добавить в служение", el("p", plan.service.name + " · " + date(day) + " · " + task, "sub"),
    ...(existing.length ? [actions(addNew, addExisting)] : [el("h3", "Записать нового")]),
    directory, selected, full, short, roles, limitField, alert, prompt, decision, submitExisting,
    backButton("Назад", leave, "wide"));
}

async function memberCreated(result, bind, day, task, person, signal, afterCreate) {
  if (bind && openBot(result.telegram?.link)) return;
  const resume = fresh => {
    install(fresh);
    if (afterCreate) return afterCreate(result);
    const role = plan.tasks.find(item => item.name === task);
    const row = assignments(plan.slots, day, task);
    const candidate = plan.people.find(item => item.membership_id != null && item.membership_id === result.membership_id);
    const target = slotNodes.get(slotKey(day, task, person));
    if (plan.status !== "draft" || !role || role.enabled === false || !target || !candidate || row.includes(candidate.key)) {
      dialog("Состав обновлён", el("p", "Участник записан. Проверьте обновлённый график и выберите назначение заново."),
        button("К графику", closeModal));
      return;
    }
    target.scrollIntoView({block: "center"});
    edit(target, day, role, person, candidate.key);
  };
  dialog("Участник записан", el("p", result.local_name + " · " + plan.service.name),
    ...(bind ? [el("p", "Не удалось открыть Telegram. Привязку можно повторить в «Команде».", "warn")] : []),
    button("Вернуться к назначению", () => run({action: "load"}, resume), "primary wide"));
  if (!bind) {
    const fresh = await post({action: "load"}, signal);
    if (active()) resume(fresh);
  }
}

function edit(target, day, role, person, candidate, seatNumber) {
  const task = role.name;
  const assigned = assignments(plan.slots, day, task);
  const add = person === undefined;
  const over = add && role.max != null && assigned.length >= role.max;
  const multiple = role.max > 1 || role.needed > 1 || assigned.length > 1;
  const position = seatNumber ?? (add ? assigned.length + 1 : assigned.indexOf(person) + 1);
  const context = actual(day, task) + " · " + task + (multiple ? " · " + position : "");
  if (over && role.strict_max) {
    dialog("Лимит задачи", el("p", context + ". Выберите имя для замены. Добавить ещё одного человека нельзя."),
      button("К графику", closeModal));
    return;
  }
  document.querySelector(".chosen")?.classList.remove("chosen");
  target.classList.add("chosen");
  const box = el("div", "", mobile.matches ? "" : "panel pad");
  const title = el("div", "", "row");
  const pickerTitle = hasMiniApp ? task+" · "+new Date(day+"T12:00Z").toLocaleDateString("ru-RU",{
    day:"numeric",month:"long",timeZone:"UTC",
  }) : context;
  title.append(el(hasMiniApp?"h2":"div", pickerTitle, hasMiniApp?"":"label"), closeButton(clearSelection));
  const field = el("label", hasMiniApp ? "" : add ? "Участник" : "Заменить на");
  const search = el("input");
  search.type = "search";
  search.autocomplete = "off";
  search.placeholder = "Поиск по имени";
  search.setAttribute("aria-label",search.placeholder);
  field.append(search);
  const choices = el("div", "", "choices");
  let selectedKey = candidate;
  const swapLabel = "⇄ Поменять местами";
  const exchange = add ? null : button(swapLabel, () => swap(day, task, person, selectedKey), "wide");
  const confirm = button(add ? "Добавить" : "Заменить", () => {
    const key = choices.querySelector(":checked").value;
    if (over) {
      dialog("Проверить назначение", el("p", context + " · " + nameOf(key)),
        el("p", "Будет " + (assigned.length + 1) + " при лимите " + role.max + ". Настройки задачи не изменятся.", "warn"),
        actions(backButton("Назад", closeModal), button("Добавить сверх лимита", () =>
          change({op: "add", day, task, new_person: key, over_limit: true}), "primary")));
    } else {
      change(add ? {op: "add", day, task, new_person: key} : {op: "replace", day, task, person, new_person: key});
    }
  }, "primary wide");
  function filter() {
    choices.replaceChildren();
    confirm.disabled = true;
    const term = search.value.toLocaleLowerCase("ru").trim();
    const groups = [el("fieldset"), el("fieldset"), el("fieldset")];
    const titles = [task, "Не «" + task + "»", "Вне состава"];
    groups.forEach((group, i) => group.append(el("legend", titles[i])));
    for (const user of candidates) {
      if (!user.name.toLocaleLowerCase("ru").includes(term)) continue;
      const label = el("label");
      const option = el("input");
      option.type = "radio";
      option.name = "person";
      option.value = user.key;
      option.disabled = user.in_roster === false;
      option.checked = !option.disabled && user.key === selectedKey;
      if (option.checked) confirm.disabled = false;
      const text = el("span", user.name);
      text.append(dateHints(user.key, plan, task), el("small", (user.key === candidate ? "Добавлен · " : "") +
        candidateDetails(user, day, task) + (busy.has(user.key) ? " · уже занят" : "")));
      label.append(option, initialsBadge(user.name), text);
      groups[option.disabled ? 2 : user.tasks.includes(task) ? 0 : 1].append(label);
    }
    for (const group of groups) {
      if (group.childElementCount > 1) choices.append(group);
    }
    if (exchange) {
      exchange.textContent = confirm.disabled && selectedKey != null
        ? swapLabel + " · " + nameOf(selectedKey) : swapLabel;
    }
    choices.scrollTop = 0;
    if (!choices.childElementCount) choices.append(el("p", "Участники не найдены.", "sub"));
  }
  const busy = new Set(Object.values(plan.slots[day] || {}).flat());
  const candidates = plan.people.filter(user => !assigned.includes(user.key)).sort((a, b) =>
    Number(b.key === candidate) - Number(a.key === candidate) ||
    Number(busy.has(a.key)) - Number(busy.has(b.key)) || a.load - b.load);
  search.addEventListener("input", filter);
  choices.addEventListener("change", event => {
    selectedKey = event.target.value;
    if (exchange) exchange.textContent = swapLabel;
    confirm.disabled = false;
  });
  filter();
  box.append(title);
  if (hasMiniApp && !add) {
    const current = el("div","","selected-member");
    const caption = el("b",nameOf(person));
    caption.append(el("small","Сейчас в черновике"));
    current.append(initialsBadge(nameOf(person)),caption);
    box.append(current);
  } else box.append(el("h2", add ? "Выберите участника" : nameOf(person)));
  if (hasMiniApp && !plan.scopes) {
    box.append(button("Изменить даты задачи", () => taskDates(task), "wide"));
  }
  if (teamEnabled && !plan.scopes) {
    box.append(button("+ Добавить в служение", () => addMember(day, task, person), "wide link"));
  }
  box.append(el("b",add ? "Кого назначить?" : "Кем заменить?"),field, choices, confirm);
  if (!add) {
    box.append(el("hr"), ...(plan.scopes ? [] : [exchange]),
      button("Снять с задачи", () => dialog("Снять с задачи?", el("p", context + " · " + nameOf(person)),
        el("p", "Остальные назначения сохранятся."), actions(backButton("Назад", closeModal),
          button("Снять", () => change({op: "remove", day, task, person}), "danger"))), "link danger wide"));
  }
  if (mobile.matches) {
    if (hasMiniApp) {
      const footer = el("div","","selection-footer");
      footer.append(button("Закрыть",clearSelection,"wide"),confirm);
      box.append(footer);
    }
    drawer.replaceChildren(box);
    drawer.showModal();
  } else {
    byId("dock").replaceChildren(box);
    document.querySelector("aside").scrollTop = 0;
    search.focus({preventScroll: true});
  }
}

const mainPart = "Дополнительные служения", secondPart = "Вторая часть";
let filterTask = "", pickedDay = "", historyOpen = false;
const automatic = new Set();
const allowed = task => !plan.scopes || plan.scopes.includes(task);
const assemblyMode = () => hasMiniApp && service === "assembly" && !!plan.programme;

function programmeRows(snapshot, day, section) {
  const box = el("div", "", "programme");
  for (const [label, person] of snapshot.programme[day][section]) {
    const row = el("div", "", "programme-row");
    row.append(el("span", label), el(person ? "b" : "small", person || "Без ответственного"));
    box.append(row);
  }
  return box;
}

function editProgramme(day, section) {
  const rows = el("div");
  const selected = plan.programme[day][section];
  const options = new Set([...selected.map(x => x[0]), ...plan.options[section]]);
  const people = new Set([...plan.people.map(p => p.name), ...plan.guests]);
  const fields = [];
  function add(name, checked, person = "") {
    const entry = el("div", "", "programme-item");
    const toggle = preferenceCheck(name, checked);
    const input = el("input");
    input.maxLength = 100;
    input.placeholder = "Имя ответственного";
    input.setAttribute("aria-label", input.placeholder);
    const choices = [["", "Без ответственного"], ...[...people].map(name => [name, name]), ["+", "Ввести имя"]];
    const who = preferenceSelect("Ответственный", person, choices);
    function update() {
      who.field.hidden = !toggle.input.checked;
      input.hidden = who.field.hidden || who.input.value !== "+";
    }
    toggle.input.onchange = who.input.onchange = update;
    update();
    entry.append(toggle.field, who.field, input);
    rows.append(entry);
    fields.push(() => toggle.input.checked && [name, who.input.value === "+" ? input.value.trim() : who.input.value]);
  }
  for (const label of options) {
    const item = selected.find(x => x[0] === label);
    add(label, !!item, item?.[1]);
  }
  const input = el("input");
  input.maxLength = 100;
  input.placeholder = section === mainPart ? "Новое служение" : "Новая задача";
  input.setAttribute("aria-label", input.placeholder);
  const append = () => {
    if (!input.value.trim()) return;
    add(input.value.trim(), true);
    input.value = "";
  };
  dialog(section + " · " + date(day), el("p", "Отметьте мероприятия. Ответственного можно выбрать позже.", "sub"),
    rows, actions(input, button("Добавить", append)),
    actions(backButton("Отмена", closeModal), button("Сохранить в черновик", () => {
      append();
      const items = fields.map(read => read()).filter(Boolean);
      run({action:"save", version:plan.version, operations:[...operations, {op:"programme", day, task:section, items}]},
        result => install(result, [], "Изменения сохранены в черновике"));
    }, "primary")));
}

function accessForm() {
  const users = plan.people.filter(p => Object.hasOwn(plan.grants, p.membership_id));
  if (!users.length) return dialog("Кто может назначать", el("p","Нет участников с подтверждённым Telegram."), backButton("Назад", settings));
  const select = preferenceSelect("Ответственный", users[0].membership_id, users.map(p => [p.membership_id, p.name]));
  const list = el("div");
  const draw = () => {
    const chosen = plan.grants[select.input.value];
    list.replaceChildren(...[...plan.access_tasks, mainPart, secondPart].map(name => {
      const field = preferenceCheck(name, chosen.includes(name));
      field.input.value = name;
      return field.field;
    }));
  };
  select.input.onchange = draw;
  draw();
  dialog("Кто может назначать", select.field, el("p","Можно менять только выбранные задачи черновика. Снимите все отметки, чтобы закрыть доступ.", "sub"), list,
    actions(backButton("Назад", settings), button("Сохранить", () => {
      const scopes = [...list.querySelectorAll("input:checked")].map(x => x.value);
      run({action:"grant", version:plan.version, member:Number(select.input.value), scopes}, result => {
        install(result, [], "Права сохранены");
      });
    }, "primary")));
}

function prepareMonth(kind) {
  run({action:"prepare", kind}, (answer, signal) => {
    const commit = async signal => {
      await post({action:"commit", nonce:answer.nonce}, signal, "app-api");
      if (!active()) return;
      const fresh = await post({action:"load"}, signal);
      if (active()) install(fresh);
    };
    if (kind === "manual") return commit(signal);
    dialog("Убрать черновик в архив?", el("p", answer.preview),
      actions(backButton("Отмена", closeModal), button("В архив", () =>
        run({action:"commit", nonce:answer.nonce}, async (_, signal) => {
          const fresh = await post({action:"load"}, signal);
          if (active()) install(fresh);
        }, "app-api"), "danger")));
  }, "app-api");
}

function propose(redo = false) {
  const task = filterTask || null;
  run({action:"suggest", version:plan.version, operations, task, redo}, async ({operations: changes}, signal) => {
    const pending = [...operations, ...changes];
    const preview = await post({action:"preview", version:plan.version, operations:pending}, signal);
    if (!active()) return;
    const rows = el("div");
    const updated = [];
    for (const day of plan.dates) {
      const card = el("div", "", "review-day");
      card.append(el("b", date(day)));
      for (const {name} of plan.tasks) {
        if (task && name !== task) continue;
        const before = assignments(plan.slots, day, name);
        const after = assignments(preview.slots, day, name);
        if (JSON.stringify(before) === JSON.stringify(after)) continue;
        const row = el("div", "", "programme-row");
        const values = el("div");
        if (before.length) values.append(el("small", "Было · " + names(before)));
        values.append(el("b", after.length ? names(after) : "Свободно", "suggestion"));
        for (const key of after) {
          updated.push(slotKey(day, name, key));
          values.append(dateHints(key, preview, name));
        }
        row.append(el("span", name), values);
        card.append(row);
      }
      if (card.childElementCount > 1) rows.append(card);
    }
    const save = button("Применить к черновику", () =>
      run({action:"save", version:plan.version, operations:pending}, result => {
        updated.forEach(key => automatic.add(key));
        install(result, [], "Предложения сохранены в черновике");
      }), "primary");
    save.disabled = !rows.childElementCount;
    dialog("Автораспределение", el("b", task || "Все задачи"),
      segmented("Режим", [["free","Свободные места"], ["redo","Заново"]], redo ? "redo" : "free", mode => propose(mode === "redo")),
      el("p", save.disabled ? "Новых предложений нет." : redo ? "Проверьте замены и снятые назначения." : "Выделены предложения. Существующие назначения сохранятся.", "sub"),
      rows, ...preview.warnings.map(x => issueLine(x,"warn")), ...preview.errors.map(x => issueLine(x,"error")),
      actions(backButton("Отмена",closeModal),save));
  });
}

function assemblyControls(snapshot, draft) {
  const form = byId("formation");
  const choices = ["", ...snapshot.tasks.map(role => role.name), mainPart, secondPart];
  if (!choices.includes(filterTask)) filterTask = "";
  const field = el("select", "", "assembly-filter");
  field.setAttribute("aria-label","Задача графика");
  for (const name of choices) field.add(new Option(name || "Все задачи", name));
  field.value = filterTask;
  field.onchange = () => choose(field.value);
  const choose = name => {
    filterTask = name;
    pickedDay = "";
    clearSelection();
    renderSheet(draft, snapshot);
    form.scrollIntoView({block:"start"});
  };
  form.append(field);
  if (!filterTask && draft && !plan.scopes) {
    form.append(button("Сформировать график", () => dialog("Весь график", el("p", monthName()),
      button("Автоматически · свободные места", () => propose(), "primary wide"),
      button("Опрос, пересчёт или Яндекс Диск", openFormation, "wide")), "mini-form"));
  }
  if (filterTask) {
    const bar = el("div", "", "row");
    bar.append(button("Все задачи", () => choose(""), "link"));
    if (![mainPart, secondPart].includes(filterTask)) {
      const active = snapshot.dates.filter(day => !snapshot.tasks.find(r => r.name === filterTask).skip_dates?.includes(day));
      bar.append(button(historyOpen ? "Скрыть историю" : "История", () => {
        historyOpen = !historyOpen;
        renderSheet(draft, snapshot);
      }, "link"), el("small", active.filter(day => assignments(snapshot.slots, day, filterTask).length).length + " из " + active.length));
    }
    form.append(bar);
  }
  return choose;
}

const slotKey = (day, task, person) => JSON.stringify([day, task, person]);

function renderSheet(draft, snapshot = plan) {
  const labels = new Map(snapshot.people.map(person => [person.key,person.name]));
  const context = JSON.stringify([service, snapshot.month, snapshot.status, draft]);
  if (context !== hintsContext) {
    shownDateHints.clear();
    hintsContext = context;
  }
  const sheet = byId("sheet");
  const dates = byId("dates");
  const assembly = assemblyMode();
  if (service === "assembly" && hasMiniApp) sheet.classList.toggle("assembly", assembly);
  byId("formation").replaceChildren();
  dates.replaceChildren();
  sheet.replaceChildren();
  assignmentNodes.clear();
  slotNodes.clear();
  if (snapshot.status === "empty") {
    const text = el("div", "", "panel pad");
    text.append(el("h2", "Графика на месяц пока нет"));
    if (snapshot.scopes) {
      text.append(el("p", "Черновик создаёт администратор служения."));
    } else if (hasMiniApp) {
      if (service === "assembly" && !snapshot.has_approved && !snapshot.poll_open)
        text.append(button("Создать пустой черновик", () => prepareMonth("manual"), "wide"));
      text.append(el("p", snapshot.poll_open
        ? "Откройте опрос, чтобы проверить ответы и составить график."
        : "Составьте график по опросу, загрузите его с Яндекс Диска или выберите «Авто»."),
        button("Сформировать график", openFormation, "primary wide"));
    } else {
      text.append(el("p", "Составьте график в личном чате с ботом."));
    }
    sheet.append(text);
    return;
  }
  const choose = assembly && assemblyControls(snapshot, draft);
  if (!assembly && hasMiniApp && !snapshot.read_only) {
    const form = button("Сформировать график", openFormation, "mini-form");
    byId("formation").append(form);
  }
  for (const role of snapshot.tasks) {
    // Limit sheet accents to validated colours. No markup or inline styles.
    if (/^#[0-9a-f]{6}$/i.test(role.color)) {
      const color = role.color;
      const style = document.querySelector("link[rel=stylesheet]").sheet;
      if (style && !palette.has(color)) {
        const className = "accent-" + color.slice(1);
        style.insertRule("." + className + " { --task-color: " + color + "; box-shadow: inset 5px 0 " + color + " }");
        palette.set(color, className);
      }
    }
  }
  for (const day of snapshot.dates) {
    const section = el("section", "", "panel");
    const title = el("div", "", "row day");
    const vacancies = snapshot.tasks.reduce((n, role) =>
      n + (role.skip_dates?.includes(day) ? 0 : Math.max(0, role.needed - assignments(snapshot.slots, day, role.name).length)), 0);
    const hints = [];
    const toggle = button("Даты", () => {
      if (shownDateHints.has(day)) shownDateHints.delete(day);
      else shownDateHints.add(day);
      updateHints();
    }, "date-toggle");
    toggle.setAttribute("aria-label", "Даты назначений за " + date(day));
    function updateHints() {
      const hidden = !shownDateHints.has(day);
      toggle.setAttribute("aria-pressed", String(!hidden));
      for (const hint of hints) hint.hidden = hidden;
    }
    const heading = el("b",hasMiniApp ? new Date(day+"T12:00:00Z").toLocaleDateString("ru-RU", {
      day:"numeric",month:"long",timeZone:"UTC",
    }) : "Вс · " + date(day));
    if (hasMiniApp) heading.append(el("small"," Вс"));
    if (assembly) {
      if (filterTask) {
        heading.textContent = date(day);
        section.classList.add("focused-task");
      }
      if (!filterTask && draft && allowed(mainPart)) title.append(heading,
        button("+ Служение", () => editProgramme(day, mainPart), "extra-service"));
      else title.append(heading);
      if (!filterTask) title.append(el("span", vacancies ? "Свободно · " + vacancies : "В сборе", vacancies ? "tag vacancy-label" : "tag ok"));
    } else title.append(heading, toggle,
      el("span", vacancies ? "Не хватает · " + vacancies : "В сборе", vacancies ? "tag" : "tag ok"));
    section.append(title);
    if (!assembly) dates.append(button(date(day), () => section.scrollIntoView({block: "start"}),
      vacancies ? "gap-day" : ""));
    else if (!filterTask) {
      const jump = button(date(day), () => {
        pickedDay = day === pickedDay ? "" : day;
        for (const node of [...dates.children, ...sheet.children]) node.removeAttribute("aria-current");
        if (pickedDay) {
          for (const node of [jump, section]) node.setAttribute("aria-current","date");
          section.scrollIntoView({block:"start"});
        }
      });
      if (day === pickedDay) for (const node of [jump,section]) node.setAttribute("aria-current","date");
      dates.append(jump);
    }
    for (const role of snapshot.tasks) {
      const task = role.name;
      if (assembly && filterTask && task !== filterTask) continue;
      if (role.skip_dates?.includes(day)) {
        const omitted = el("div","","slot read");
        omitted.append(el("div",task,"role"),el("span","Нет","sub"));
        section.append(omitted);
        continue;
      }
      const keys = assignments(snapshot.slots, day, task);
      const editable = draft && allowed(task) && role.enabled !== false;
      const viaDraft = hasMiniApp && !plan.scopes && !draft && plan.status==="approved" && !plan.read_only && role.enabled !== false;
      function startDraft() {
        dialog("Создать черновик?",el("p",task+" · "+when),
          el("p","Изменения будут в черновике. Для напоминаний останется утверждённый график."),
          actions(backButton("Назад",closeModal),button("Создать черновик",()=>createDraft(day,task),"primary")));
      }
      const row = el("div", "", editable || viaDraft ? "slot" : "slot read");
      const label = assembly ? button(task, () => choose(task), "role task-month") :
        el("div", task, "role " + (palette.get(role.color) || ""));
      if (assembly && filterTask) label.hidden = true;
      const multiple = role.max > 1 || role.needed > 1 || keys.length > 1;
      if (!multiple && task.length > 9) row.classList.add("long-role");
      if (multiple) {
        row.classList.add("multiple");
        label.append(el("small", keys.length + (role.max == null ? "" : " из " + role.max) + " · минимум " + role.needed,
          keys.length < role.needed ? "tag" : "tag ok"));
      }
      const when = actual(day, task, snapshot);
      if (when !== "вс " + date(day)) label.append(el("small", when));
      if (draft && role.enabled === false) label.append(el("small", "Задача выключена или удалена"));
      const fields = el("div");
      function slot(person, optional = false) {
        const number = fields.childElementCount + 1;
        const empty = person === undefined;
        const text = empty ? (optional ? "По необход." : "Свободно") : labels.get(person) || "Участник вне состава";
        const item = editable ? button("", () => edit(item, day, role, person, undefined, number), "person") : viaDraft ? button("",startDraft,"person") : el("div", "", "person");
        const changed = draft && snapshot.has_approved && !assignments(snapshot.approved, day, task).includes(person);
        const value = el("span", "", "person-value");
        if (assembly && filterTask) {
          const period = empty ? when : personPeriod(snapshot, day, task, person);
          if (period !== "вс " + date(day)) value.append(el("small",period,"actual-period"));
        }
        if (multiple) item.append(el("span", String(number), "seat-number"));
        if (assembly && empty && !optional && editable) value.append(el("b", "Выбрать", "tag vacancy-label"));
        else if (assembly && draft && automatic.has(slotKey(day, task, person))) value.append(el("b", text, "suggestion"));
        else value.append(el("b", text, empty ? optional ? "change" : "danger" : changed ? "change" : ""));
        if (empty) {
          if (!assembly && (editable || viaDraft)) item.append(el("span", "+", "empty-icon"));
          item.classList.add("vacancy");
          if (!optional) item.classList.add("required-seat");
        } else {
          const hint = dateHints(person, snapshot, task);
          hints.push(hint);
          value.append(hint);
          const actualDay = snapshot.slot_dates?.[day]?.[task]?.[person] || day;
          const key = workKey(person, actualDay);
          if (!assignmentNodes.has(key)) assignmentNodes.set(key, []);
          assignmentNodes.get(key).push(item);
          if (!editable && !viaDraft) item.tabIndex = -1;
        }
        const key = slotKey(day, task, person);
        if (!slotNodes.has(key)) slotNodes.set(key, item);
        item.append(value);
        if (editable || viaDraft) {
          item.setAttribute("aria-label", when + " · " + task + (multiple ? " · " + number : "") + " · " + text);
          item.append(el("small", "⌄", "chevron"));
        }
        fields.append(item);
      }
      keys.forEach(key => slot(key));
      for (let i = keys.length; i < role.needed; i++) slot();
      const capacity = Math.max(1, role.max || 0);
      while (fields.childElementCount < capacity) slot(undefined, true);
      row.append(label, fields);
      if ((editable || viaDraft) && (!assembly || multiple)) {
        const plus = button("+", viaDraft ? startDraft : () => edit(plus, day, role), "add");
        plus.setAttribute("aria-label", "Добавить участника · " + task + " · " + when);
        if (!slotNodes.has(slotKey(day, task))) slotNodes.set(slotKey(day, task), plus);
        row.append(plus);
      }
      section.append(row);
      for (const issue of snapshot.issues || []) {
        if (issue.day === day && issue.task === task) {
          section.append(el("p", issue.text, issue.level === "error" ? "error" : "warn"));
        }
      }
    }
    if (assembly) {
      for (const part of [mainPart,secondPart]) {
        if (filterTask && filterTask !== part) continue;
        const filled = snapshot.programme[day][part].length;
        if (part === secondPart || filterTask) {
          const line = el("div","","row programme-title");
          line.append(el("b", part + (!filled && !draft ? " · нет" : "")));
          if (draft && allowed(part)) line.append(button(filled ? "Изменить" : "+ Добавить", () => editProgramme(day, part), "link"));
          section.append(line);
        }
        if (filled) section.append(programmeRows(snapshot,day,part));
      }
    }
    updateHints();
    if (assembly && filterTask && historyOpen) for (const hint of hints) hint.hidden = false;
    sheet.append(section);
  }
  if (assembly && draft && filterTask && allowed(filterTask) &&
      snapshot.tasks.some(t => t.name === filterTask && t.enabled !== false))
    sheet.append(button("Автоматически", () => propose(), "primary wide"));
}

function botLink(url) {
  return typeof url === "string" && /^https:\/\/t\.me\/[A-Za-z0-9_]+\?start=[A-Za-z0-9_-]{1,64}$/.test(url);
}

function openBot(url) {
  if (!botLink(url) || !tg.openTelegramLink) return false;
  try {
    tg.openTelegramLink(url);
    tg.close?.();
    return true;
  } catch {
    return false;
  }
}

function goToBot(title, url) {
  const open = () => {
    if (!openBot(url)) dialog(title, el("p", "Не удалось открыть личный чат. Обновите редактор или перейдите в меню «График» в боте."),
      backButton("К параметрам", settings));
  };
  if (!operations.length) return open();
  dialog("Перейти в Telegram?", el("p", title + " · " + plan.service.name + " · " + monthName()),
    el("p", "При закрытии редактора несохранённые правки будут потеряны. Вернитесь к графику, чтобы сохранить черновик.", "warn"),
    actions(button("К графику", closeModal), button("Уйти без сохранения", open, "danger")));
}

function leavePreference(next) {
  const dirty = preferenceGuard;
  preferenceGuard = null;
  if (dirty?.resume) return dirty.resume();
  if (!dirty?.()) return next();
  preferenceGuard = dirty;
  const resume = snapshotDialog();
  const keep = button("Оставить в форме", () => {
    if (dirty.keep) dirty.keep();
    else formDrafts.set("poll", {version: plan.version, resume});
    preferenceGuard = null;
    next();
  }, "primary");
  dialog("Выйти из формы?", el("p", "Правки можно оставить до обновления страницы. Настройки служения не изменятся."),
    keep,
    actions(backButton("Продолжить правки", resume), button("Отменить правки", () => {
      preferenceGuard = null;
      next();
    }, "danger")));
  // Esc and the close icon on the confirmation keep the draft, too.
  preferenceGuard = {resume};
}

function resumePreference(key) {
  const draft = formDrafts.get(key);
  formDrafts.delete(key);
  if (!draft || draft.version !== plan.version) return false;
  draft.resume();
  return true;
}

function preferenceGroup(title, ...fields) {
  const section = el("details", "", "preference-group");
  const content = el("div", "", "preference-body");
  content.append(...fields);
  section.append(el("summary", title), content);
  return section;
}

function preferenceSelect(label, value, options) {
  const field = el("label", label);
  const input = el("select");
  for (const [key, title] of options) input.append(new Option(title, String(key)));
  input.value = String(value);
  field.append(input);
  return {field, input};
}

function preferenceCheck(title, checked) {
  const field = el("label", "", "preference-check");
  const input = el("input");
  input.type = "checkbox";
  input.checked = checked;
  field.append(input, title);
  return {field, input};
}

function preferenceIntro(message = "") {
  const intro = el("div");
  if (message) {
    const status = el("p", message, "change");
    status.setAttribute("role", "status");
    intro.append(status);
  }
  intro.append(el("p", plan.service.name + " · для всех месяцев", "sub"));
  return intro;
}

function textPreferences(data, message = "", publicationBack = null) {
  const group = (title, items) => preferenceGroup(title, ...items.map(item => {
    const row = button("", () => editPreferenceText(data, item, publicationBack), "preference-row");
    row.append(el("span", item.title), el("small", item.value == null ? "Встроенный" : "Свой текст"));
    return row;
  }));
  const common = button("Общее сообщение", () => template(
    () => textPreferences(data, "Общее сообщение сохранено.", publicationBack)), "wide");
  const schedule = group("График", data.texts.filter(item => ["pub", "pubupd"].includes(item.kind)));
  schedule.lastElementChild.append(common);
  if (publicationBack) {
    schedule.open = true;
    dialog("Тексты публикации", preferenceIntro(message), schedule.lastElementChild,
      group("Короткие фразы", data.texts.filter(item => item.kind.startsWith("ph."))),
      actions(backButton("К публикации", publicationBack, "wide")));
    return;
  }
  dialog("Тексты служения", preferenceIntro(message),
    group("Опрос", data.texts.filter(item => ["intro", "q", "rem", "chat", "done"].includes(item.kind))),
    schedule, group("Короткие фразы", data.texts.filter(item => item.kind.startsWith("ph."))),
    backButton("К параметрам", settings, "wide"));
}

function preferenceForm(title, content, category, read, initial, back, saved, valid = () => true) {
  const dirty = () => JSON.stringify(initial) !== JSON.stringify(read());
  const preview = el("div", "", "preference-sample note");
  preview.setAttribute("role", "status");
  const payload = suffix => ({action: category + "_" + suffix, version: initialVersion, ...read()});
  const initialVersion = plan.version;
  const isView = category === "view";
  const show = button(isView ? "Пример" : "Предпросмотр", () => {
    run(payload("preview"), result => {
      if (isView && result.source) {
        const resume = snapshotDialog();
        const source = result.source + (operations.length ? " · Без несохранённых правок" : "");
        if (result.png) return picture({...result, source}, resume);
        return dialog("Пример отправки", el("p", source, "sub"), el("pre", result.sample, "note"),
          actions(backButton("К настройкам", resume)));
      }
      preview.replaceChildren(el("b", "Предпросмотр"), el("p", result.preview));
      preview.scrollIntoView({block: "nearest"});
    });
  }, "wide");
  const save = button("Сохранить", () => {
    if (!dirty() || !valid()) return;
    run(payload("save"), result => {
      plan.version = result.version;
      saved(result);
    });
  }, "primary");
  const update = () => {
    preview.replaceChildren();
    show.disabled = !valid();
    save.disabled = show.disabled || !dirty();
  };
  content.addEventListener("input", update);
  content.addEventListener("change", update);
  const previous = backButton("Назад", () => leavePreference(back));
  if (isView) {
    const intro = el("div");
    intro.append(el("h3", plan.service.name + " · " + monthName()),
      el("small", "Общие настройки публикации", "sub"));
    dialog(title, intro, content, preview, actions(previous, show, save));
  } else dialog(title, preferenceIntro(), content, show, preview, actions(previous, save));
  preferenceGuard = dirty;
  update();
  return update;
}

function editPreferenceText(data, item, publicationBack) {
  const parent = snapshotDialog();
  const content = el("div");
  const label = el("label", "Текст шаблона");
  const input = el("textarea");
  input.value = item.value ?? item.default;
  label.append(input);
  const count = el("small");
  const tokens = el("div", "", "preference-tokens");
  const initial = {kind: item.kind, value: item.value ?? null};
  const draftKey = "text:" + item.kind;
  const draft = formDrafts.get(draftKey);
  let builtin = item.value == null;
  if (draft && draft.initial === initial.value) {
    input.value = draft.text;
    builtin = draft.builtin;
  }
  formDrafts.delete(draftKey);
  const read = () => ({kind: item.kind, value: builtin ? null : input.value.trim()});
  const valid = () => {
    const length = [...input.value].length;
    count.textContent = (builtin ? "Встроенный" : "Свой текст") + " · " + length + " из " + item.limit;
    return builtin || (length <= item.limit && input.value.trim().length > 0);
  };
  input.addEventListener("input", () => { builtin = false; });
  for (const name of item.fields) {
    const token = "{" + name + "}";
    tokens.append(button(token, () => {
      input.setRangeText(token, input.selectionStart, input.selectionEnd, "end");
      input.focus();
      builtin = false;
      update();
    }));
  }
  content.append(label, count, tokens, button("Вернуть встроенный", () => {
    input.value = item.default;
    builtin = true;
    update();
  }, "link"));
  if (["intro", "q"].includes(item.kind)) {
    content.append(el("p", "В режиме «Наоборот» проверьте формулировку своего текста.", "sub"));
  }
  content.append(el("p", ["pub", "pubupd"].includes(item.kind)
    ? "Пример для графика на " + monthName() + "." : "Пример для ближайшего опроса.", "sub"));
  const update = preferenceForm(item.title, content, "text", read, initial, parent,
    result => textPreferences(result, "Шаблон сохранён.", publicationBack), valid);
  preferenceGuard.keep = () => formDrafts.set(draftKey, {text: input.value, builtin, initial: initial.value});
}

function viewPreferences(data, message = "", publicationBack = null) {
  const draft = formDrafts.get("view");
  formDrafts.delete("view");
  const view = draft && draft.version === plan.version ? draft.view : data.view;
  const content = el("div");
  const format = preferenceSelect("Формат", view.format, [["text", "Текст"], ["png", "Картинка"]]);
  const changes = preferenceCheck("Показывать изменения", view.show_changes);
  const update = preferenceSelect("При обновлении", view.update,
    [["edit", "Отредактировать сообщение"], ["new", "Отправить новое и удалить старое"]]);
  const change = preferenceSelect("При смене формата", view.switch,
    [["replace", "Заменить прежний формат"], ["add", "Оставить оба"]]);
  if (message) content.append(el("p", message, "change"));
  content.className = "view-options";
  format.field.hidden = true;
  content.append(channelBadges(), format.field, segmentsFor(format.input,"Формат",[["text","Текст"],["png","Картинка"]]),
    changes.field, update.field, change.field,
    el("p", "Настройки применятся при следующей публикации. Сообщения в чатах не изменятся.", "note"));
  const read = () => ({view: {format: format.input.value, show_changes: changes.input.checked,
    update: update.input.value, switch: change.input.value}});
  preferenceForm("Вид отправки", content, "view", read, {view: data.view}, publicationBack || settings,
    result => {
      plan.publication_view = result.view;
      plan.publication_format = result.view.format;
      viewPreferences(result, "Вид отправки сохранён.", publicationBack);
    });
  preferenceGuard.keep = () => formDrafts.set("view", {version: plan.version, view: read().view});
}

function pollPreferences(data) {
  if (resumePreference("poll")) return;
  const poll = data.poll;
  if (!poll) {
    dialog("Настройки опроса", el("p", "Обновите редактор, чтобы получить параметры опроса."),
      backButton("К параметрам", settings));
    return;
  }
  const enabled = preferenceCheck("Автозапуск каждый месяц", poll.enabled);
  const time = (title, value) => {
    const field = el("label", title);
    const input = el("input");
    input.type = "time";
    input.value = value;
    field.append(input);
    return {field, input};
  };
  const start = time("Начало", poll.start_time);
  const end = time("Окончание", poll.deadline_time);
  const range = (low, high, label) => Array.from({length: high - low + 1}, (_, i) => [i + low, label(i + low)]);
  const days = n => n + (n === 1 ? " день" : n < 5 ? " дня" : " дней");
  const duration = preferenceSelect("Срок ответа", poll.duration_days, range(1, 6, days));
  const remind = preferenceSelect("Напомнить не ответившим", poll.remind_days, []);
  const reminders = value => {
    const last = Number(duration.input.value) - 1;
    remind.input.replaceChildren(...range(0, last, n => n ? "За " + days(n) + " до срока" : "Не напоминать")
      .map(([n, title]) => new Option(title, String(n))));
    remind.input.value = String(Math.min(value, last));
  };
  reminders(poll.remind_days);
  duration.input.addEventListener("change", () => reminders(Number(remind.input.value)));
  const missingChat = el("p", "Подключите групповой чат до запуска опроса.", "warn");
  const timing = preferenceGroup("Запуск и напоминания", enabled.field, missingChat,
    el("p", "Время бота. Автозапуск в понедельник последней полной недели перед месяцем графика.", "sub"),
    start.field, duration.field, end.field, remind.field);
  const day = n => n === 0 ? "Воскресенье" : ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"][(n + 7) % 7]
    + " · вс " + (n > 0 ? "+" : "−") + Math.abs(n);
  const from = preferenceSelect("Начало периода", poll.day_from, range(-6, 0, day));
  const to = preferenceSelect("Конец периода", poll.day_to, range(0, 6, day));
  const format = preferenceSelect("Варианты ответа", poll.format,
    [["plain", "Только даты"], ["dates", "Даты + задачи"], ["tasks", "Даты и задачи отдельно"]]);
  const reverse = preferenceCheck("Наоборот · отмечать недоступные дни", poll.reverse_poll);
  const periods = el("p", "Опрос автоматически покажет периоды вместо отдельных дат.", "sub");
  const options = preferenceGroup("Варианты и дни служения", format.field, reverse.field,
    el("p", "Проверьте свои тексты перед запуском в режиме «Наоборот».", "sub"), from.field, to.field, periods);
  const limits = range(1, 5, days);
  const min = preferenceSelect("Минимум на человека", poll.month_min, [[0, "Без минимума"], ...limits]);
  const max = preferenceSelect("Максимум на человека", poll.month_max,
    [[null, "Без максимума"], [0, "0 дней"], ...limits]);
  const priority = preferenceSelect("Приоритет распределения", poll.allocation_priority,
    [[1, "Равномерная нагрузка"], [2, "Сначала ответившие"]]);
  const load = preferenceGroup("Нагрузка и приоритет", min.field, max.field, priority.field,
    el("p", "Личные лимиты можно изменить в карточке участника.", "sub"));
  const weekdays = [[null, "Как у служения"], ...range(-6, 6, day)];
  const members = poll.people.map(person => ({key: person.key, ...preferenceSelect(person.name, person.day, weekdays)}));
  const personal = preferenceGroup("Свой день участника", ...members.map(member => member.field));
  const number = node => Number(node.input.value);
  const optional = node => node.input.value === "null" ? null : number(node);
  const read = () => ({
    enabled: enabled.input.checked, start_time: start.input.value, deadline_time: end.input.value,
    duration_days: number(duration), remind_days: number(remind), format: format.input.value,
    reverse_poll: reverse.input.checked, day_from: number(from), day_to: number(to),
    month_min: number(min), month_max: optional(max), allocation_priority: number(priority),
    people: members.map(member => ({key: member.key, day: optional(member)})),
  });
  const original = JSON.stringify(read());
  const dirty = () => original !== JSON.stringify(read());
  const body = el("div", "", "poll-settings");
  if (data.running) body.append(el("p", "Текущий опрос сохранит свои варианты и ответы. Приоритет повлияет на следующий расчёт.", "warn"));
  body.append(timing, options, load);
  if (members.length) body.append(personal);
  const dateWarning = el("p", "Изменение дней затронет и текущий график. Проверьте даты перед повторной публикацией.", "warn");
  const warning = el("p", "", "warn");
  warning.setAttribute("role", "status");
  const save = button("Сохранить", () => {
    if (save.disabled) return;
    run({action: "poll_save", version: data.version, poll: read()}, async (result, signal) => {
      // The window and personal dates can affect validation of the pending edits.
      preferenceGuard = null;
      const message = "Параметры опроса сохранены. Опрос не запускался.";
      plan.version = result.version;
      const pending = operations.slice();
      const followUp = pending.length
        ? {action: "preview", version: result.version, operations: pending}
        : {action: "load"};
      const apply = next => install(next, pending, message);
      dialog("Настройки опроса", el("p", message), button("Обновить график", () => run(followUp, apply)));
      const next = await post(followUp, signal);
      if (active()) apply(next);
    });
  }, "primary");
  const update = () => {
    const value = read();
    periods.hidden = !data.window_options || !(value.day_from || value.day_to);
    format.field.hidden = !periods.hidden;
    missingChat.hidden = !value.enabled || data.has_chat;
    dateWarning.hidden = value.day_from === poll.day_from && value.day_to === poll.day_to
      && value.people.every((member, index) => member.day === poll.people[index].day);
    warning.textContent = !value.start_time || !value.deadline_time ? "В разделе «Запуск и напоминания» укажите время."
      : value.month_max !== null && value.month_min > value.month_max
      ? "В разделе «Нагрузка и приоритет» минимум превышает максимум." : "";
    warning.hidden = !warning.textContent;
    save.disabled = !dirty() || !warning.hidden;
  };
  body.addEventListener("input", update);
  body.addEventListener("change", update);
  dialog("Настройки опроса", preferenceIntro(), body, dateWarning, warning,
    actions(backButton("К параметрам", () => leavePreference(settings)), save));
  preferenceGuard = dirty;
  update();
}

function openReplacements(day) {
  if (!operations.length) {
    run({action: "replacement_options", version: plan.version}, result => replacementDates(result, day));
    return;
  }
  dialog("Сохранить правки в черновике?",
    el("p", "Замены вносятся в действующий график. Чтобы не потерять правки, сначала сохраните черновик. Он не будет утверждён или отправлен в чат."),
    actions(button("К графику", closeModal), button("Сохранить и продолжить", () => {
      run({action: "save", version: plan.version, operations}, async (fresh, signal) => {
        install(fresh, [], "Черновик сохранён.");
        const result = await post({action: "replacement_options", version: fresh.version}, signal);
        if (active()) replacementDates(result, day);
      });
    }, "primary")));
}

function replacementDates(data, selected) {
  const days = [...new Set(data.slots.map(slot => slot.day))].sort();
  const selectedDay = days.includes(selected) ? selected : days[0];
  const dates = el("nav", "", "replacement-dates");
  dates.setAttribute("aria-label", "Дата замены");
  for (const day of days) {
    const item = button(date(day), () => replacementDates(data, day));
    item.setAttribute("aria-pressed", String(selectedDay === day));
    dates.append(item);
  }
  const body = el("div", "", "replacement-list");
  const slots = data.slots.filter(item => item.day === selectedDay);
  const numbers = new Map();
  for (const slot of slots) {
    const number = (numbers.get(slot.task) || 0) + 1;
    numbers.set(slot.task, number);
    const multiple = slots.some(item => item !== slot && item.task === slot.task);
    const row = button("", () => replacementPeople(data, slot), "replacement-row");
    row.append(el("small", slot.task + (multiple ? " · " + number : "") + (slot.period ? " · " + slot.period : "")), el("b", slot.name));
    body.append(row);
  }
  dialog("Замены", el("p", plan.service.name + " · " + monthName() + " · действующий график", "sub"),
    ...(plan.transfers?.length ? [button("Перенести замены в черновик", transfer, "wide")] : []),
    dates, selectedDay ? el("h3", "Кого заменить · " + date(selectedDay)) :
      el("p", "В утверждённом графике нет доступных назначений для замены."),
    body, backButton("К параметрам", settings, "wide"));
}

function replacementPeople(data, slot, filter = "") {
  const search = el("input");
  search.type = "search";
  search.value = filter;
  search.placeholder = "Поиск по имени";
  search.setAttribute("aria-label", search.placeholder);
  const list = el("div", "", "replacement-list");
  const back = () => replacementDates(data, slot.day);
  const add = button("+ Добавить в служение", () => {
    run({action: "create_options"}, result => memberForm(result, slot.day, slot.task, undefined, member => {
      dialog("Состав обновлён", el("p", member.local_name + " · " + plan.service.name),
        backButton("К заменам", () => openReplacements(slot.day), "primary wide"));
    }), "team-api");
  }, "wide link");
  const normalize = value => value.toLocaleLowerCase("ru").replaceAll("ё", "е").trim();
  function draw() {
    list.replaceChildren();
    const term = normalize(search.value);
    for (const person of slot.candidates) {
      if (!normalize(person.name).includes(term)) continue;
      const row = button("", () => {
        run({action: "replacement_preview", version: data.version, slot: slot.key, candidate: person.key},
          result => replacementReview(result, slot, person, () => replacementPeople(data, slot, search.value)));
      }, "replacement-row");
      const info = [daysLabel(person.load) + " за месяц"];
      if (person.busy) info.push("уже занят в этот день");
      if (person.at_limit) info.push("достигнут лимит");
      if (person.dates.length) info.push("даты · " + person.dates.map(date).join(", "));
      row.append(el("b", person.name), el("small", info.join(" · ")));
      list.append(row);
    }
    if (!list.childElementCount) list.append(el("p", term ? "Участники не найдены." : "Нет доступных кандидатов для этой задачи."));
  }
  search.addEventListener("input", draw);
  draw();
  dialog("Кем заменить?", el("p", (slot.period || date(slot.day)) + " · " + slot.task + " · " + slot.name),
    el("p", "Действующий график", "sub"),
    button("Обмен датами", () => replacementExchange(data, slot, search.value), "wide"),
    ...(teamEnabled ? [add] : []), search, list, backButton("К дате", back, "wide"));
}

function replacementExchange(data, slot, search) {
  const list = el("div", "", "replacement-list");
  const days = new Set(slot.candidates.flatMap(person => person.dates));
  days.delete(slot.day);
  for (const day of [...days].sort()) {
    list.append(el("h3", date(day)));
    for (const person of slot.candidates.filter(item => item.dates.includes(day))) {
      const row = button(person.name, () => {
        run({action: "replacement_preview", version: data.version, slot: slot.key, candidate: person.key}, result => {
          const options = result.options.filter(option => option.swap_date === day);
          replacementReview({...result, options}, slot, person, () => replacementExchange(data, slot, search));
        });
      }, "replacement-row");
      list.append(row);
    }
  }
  if (!days.size) list.append(el("p", "Нет подходящих назначений для обмена.", "sub"));
  dialog("Поменять местами", el("p", slot.name + " · " + (slot.period || date(slot.day)) + " · " + slot.task),
    el("p", "Выберите вторую дату для этой задачи.", "sub"), list,
    backButton("Назад", () => replacementPeople(data, slot, search), "wide"));
}

function replacementReview(data, slot, person, back) {
  const dates = [...new Set(data.options.map(option => option.swap_date).filter(day => day !== slot.day))]
    .sort((a, b) => (a || "").localeCompare(b || ""));
  if (!dates.length) {
    dialog("Замена недоступна", el("p", "Нет подходящих вариантов. Выберите другого участника."), backButton("Назад", back));
    return;
  }
  const modes = preferenceSelect("Действие", dates.includes(null) ? null : dates[0],
    dates.map(day => [day, day ? "Обмен датами · " + (slot.period || date(slot.day)) + " и " + date(day) : "Только замена · " + (slot.period || date(slot.day))]));
  const body = el("div");
  const buttons = actions(backButton("Назад", back));
  const save = button("Подтвердить замену", () => {
    if (!selected?.token || selected.error || save.disabled) return;
    save.disabled = true;
    dialog("Сохраняем замену", el("p", "Если соединение прервётся, сначала проверьте действующий график."),
      button("Обновить график", refresh));
    run({action: "replacement_commit", version: data.version, token: selected.token}, async (result, signal) => {
      if (!result.saved) throw new Error();
      const message = "Замены сохранены в действующем графике.";
      dialog("Замены сохранены", el("p", message), button("Обновить график", refresh));
      const fresh = await post({action: "load"}, signal);
      if (!active()) return;
      install(fresh, [], message);
      dialog("Замены сохранены", ...replacementChanges(selected),
        ...(fresh.status === "draft" ? [el("p", "Черновик не изменился. Перед утверждением сравните его с действующим графиком.", "warn")] : []),
        ...(fresh.transfers?.length ? [button("Сравнить и перенести замены", transfer, "wide")] : []),
        actions(backButton("К заменам", () => openReplacements(slot.day)), button("К графику", closeModal, "primary")));
    });
  }, "primary");
  buttons.append(save);
  let selected;
  function show(option) {
    selected = option;
    body.replaceChildren(...replacementChanges(option));
    for (const warning of option.warnings) body.append(el("p", warning, "warn"));
    if (option.error) body.append(el("p", option.error, "error"));
    save.disabled = !!option.error || !option.token;
    save.textContent = option.together ? "Назначить с расхождением" : option.outside_team ? "Назначить вне смены"
      : option.swap_date ? "Подтвердить обмен" : "Подтвердить замену";
  }
  const linked = el("div");
  function selectMode() {
    const choices = data.options.filter(option => String(option.swap_date) === modes.input.value);
    linked.replaceChildren();
    if (choices.length > 1) {
      const choice = preferenceSelect(choices[0].duty ? "Связанная задача · " + choices[0].duty : "Связанные назначения", 0, choices.map((option, i) =>
        [i, option.duty_changed ? "Поменять также связанные задачи" : "Оставить как есть"]));
      choice.input.addEventListener("change", () => show(choices[Number(choice.input.value)]));
      linked.append(choice.field);
    }
    show(choices[0]);
  }
  modes.input.addEventListener("change", selectMode);
  selectMode();
  dialog("Проверка замены", el("p", plan.service.name + " · действующий график", "sub"),
    el("p", slot.task + " · " + slot.name + " и " + person.name), modes.field, linked, body,
    el("p", "После подтверждения бот уведомит участников, администраторов и подключённые чаты служения.", "sub"), buttons);
}

function replacementChanges(option) {
  return option.changes.map(change => {
    const row = el("p", "", "replacement-change");
    row.append(el("small", (change.period || date(change.day)) + " · " + change.task),
      el("b", change.new_name), " — вместо: " + change.old_name);
    return row;
  });
}

function openFormation() {
  if (operations.length) {
    dialog("Сохраните изменения", el("p", "Перед формированием графика сохраните черновик или отмените правки."),
      button("К графику", closeModal, "wide"));
    return;
  }
  if (!canLeaveForms()) return;
  location.href = "app?" + new URLSearchParams({service, month, page: "form"});
}

function pollAlert(action) {
  const box = action ? button("", action, "poll-alert") : el("div", "", "poll-alert");
  const deadline = plan.poll_deadline?.replace(/ МСК$/, "");
  box.append(el("b", deadline ? "Опрос идёт до " + deadline + " МСК" : "Опрос идёт"));
  if (plan.poll_answered != null && plan.poll_total != null) {
    box.append(el("small", "Ответили " + plan.poll_answered + " из " + plan.poll_total));
  }
  if (action) box.append(el("small", "Перейти к опросу ›"));
  return box;
}

const dateChoices = new Map();
function taskDates(selected, loaded) {
  const back = modal.open ? snapshotDialog() : parentPage && query.get("panel")==="dates" ? returnToParent : closeModal;
  if (operations.length) {
    dialog("Даты задач",el("p","Сначала сохраните правки графика."),actions(backButton("Назад",back)));
    return;
  }
  if (!loaded) return run({action:"info"}, info=>taskDates(selected,info),"app-api");
  showDates(loaded);
  function showDates(info) {
    if (info.editor_version !== plan.version) {
      dialog("График изменился",el("p","Обновите график перед изменением дат."),actions(backButton("Назад",back)));
      return;
    }
    const draft = plan.status!=="empty" && !plan.read_only && parentPage!=="form" && !info.poll?.open;
    const dates = info.dates;
    const tasks = info.tasks.filter(t=>t.enabled && (!selected || t.name===selected));
    const list = el("div","","date-list");
    for (const task of tasks) {
      const role = plan.tasks.find(t=>t.name===task.name);
      if (draft && !role) continue;
      const initial = draft ? dates.filter(d=>!role.skip_dates?.includes(d)) : task.selected;
      const summary = initial==null ? "Укажите даты" : initial.length===dates.length ?
        "Каждый день служения" : initial.map(date).join(", ") || "Нет весь месяц";
      const choice = button("",()=>editDates(task,initial,snapshotDialog()),"wide calendar-choice");
      choice.append(el("b",task.name),el("small",summary));
      list.append(choice);
      if (selected) return editDates(task,initial,back);
    }
    dialog("Даты задач",el("h3",monthName()),el("p",draft?"Для черновика":"Для следующего расчёта","sub"),
      list.children.length ? list : el("p","Нет активных задач."),actions(backButton("Назад",back)));

    function editDates(task,initial,previous) {
      const key = [info.version,task.key,draft].join(":");
      const chosen = dateChoices.get(key) || new Set(initial || []);
      dateChoices.set(key,chosen);
      const grid = el("div","","date-list");
      const check = button("Проверить изменения",review,"primary");
      const occupants = day=>draft ? assignments(plan.slots,day,task.name) : [];
      function update() {
        check.disabled = initial!=null && initial.length===chosen.size && initial.every(d=>chosen.has(d));
        for (const [i,item] of [...grid.children].entries()) {
          const day = dates[i], on = chosen.has(day), keys = occupants(day);
          const title = el("span",new Date(day+"T12:00Z").toLocaleDateString("ru-RU",{
            day:"numeric",month:"long",timeZone:"UTC",
          }));
          title.append(el("small",on ? (keys.length ? names(keys) : draft ? "Свободно" : "Нужен ответственный")
            : keys.length ? "Будет снято · "+names(keys) : "Задача не нужна"));
          item.setAttribute("aria-pressed",String(on));
          item.replaceChildren(title,el("span",on?"✓ Нужен":"Нет",on?"tag ok":"tag"));
        }
      }
      for (const day of dates) grid.append(button("",()=>{
        if (chosen.has(day)) chosen.delete(day); else chosen.add(day);
        update();
      },"wide calendar-choice"));
      update();
      dialog("Даты задачи",el("h3",task.name+" · "+monthName()),el("p","Выберите, когда нужен ответственный."),
        grid,actions(button("Все даты",()=>{dates.forEach(d=>chosen.add(d));update();},"link"),
          button("Снять все",()=>{chosen.clear();update();},"link")),
        el("p",draft?"Изменения попадут в черновик. До утверждения действует прежний график.":
          (task.frequency==="every" ? "Задача станет выборочной. Даты нужно будет указать для каждого месяца. " : "")+
          "Даты применятся при следующем расчёте. Ответы опроса сохранятся.","note"),
        actions(backButton("Назад",previous),check));
      function review() {
        const resume = snapshotDialog();
        const selected = dates.filter(day=>chosen.has(day));
        const removed = dates.filter(day=>!chosen.has(day) && occupants(day).length);
        const confirm = button(!selected.length?"Не нужна весь месяц":removed.length?"Снять и сохранить":"Сохранить",()=>{
          run({action:"calendar",key:task.key,version:info.version,frequency:"selected",selected,draft,
            confirm_empty:!selected.length,confirm_remove:!!removed.length},async (_,signal)=>{
            dateChoices.delete(key);
            if (parentPage==="form") return returnToParent();
            const updated = await post({action:"load"},signal);
            if (active()) install(updated,[],draft?"Даты сохранены в черновике.":"Даты сохранены для расчёта.");
          },"app-api");
        },"primary");
        dialog("Проверка дат",el("h3",task.name+" · "+monthName()),
          el("p",selected.length?"Нужен ответственный · "+selected.map(date).join(", "):"Задача не нужна весь месяц."),
          ...removed.map(day=>el("p",date(day)+" · Будет снято · "+names(occupants(day)),"warn")),
          actions(backButton("Назад",resume),confirm));
      }
    }
  }
}

function settings() {
  if (parentPage && !formDrafts.size && ["texts","poll","view"].includes(query.get("panel")) && modal.open) return returnToParent();
  const grid = el("div", "", "settings-grid");
  const icons = {
    form: "M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM7 3v4m10-4v4M3 10h18m-9 3v5m-2.5-2.5h5",
    poll: "M4 20V9m8 11V4m8 16v-7M2 20h20",
    team: "M4 21v-2a6 6 0 0 1 12 0v2M10 3a4 4 0 1 0 0 8 4 4 0 1 0 0-8m8 2a3 3 0 0 1 0 6m0 3q4 1 4 7",
    history: "M3 11a9 9 0 1 1 3 8M3 5v6h6M12 7v5l3 2",
    workload: "M4 20V9m5 11V4m5 16v-7m5 7V7M2 20h20",
    repl: "M3 7h17m-4-4 4 4-4 4M21 17H4m4-4-4 4 4 4",
    picture: "M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2ZM3 17l5-5 4 4 4-6 5 7M10 8a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0",
    texts: "m4 16 12-12q1-1 2 0l2 2q1 1 0 2L8 20l-5 1 1-5ZM14 6l4 4",
    view: "M2 12q10-15 20 0-10 15-20 0Zm13 0a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
    send: "M3 10 21 3l-7 18-3-8-8-3Zm8 3L21 3",
  };
  function tile(title, icon, detail, action, enabled = true) {
    const item = button("", action);
    const mark = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const path = document.createElementNS(mark.namespaceURI, "path");
    path.setAttribute("d", icons[icon]);
    mark.setAttribute("viewBox", "0 0 24 24");
    mark.setAttribute("aria-hidden", "true");
    mark.append(path);
    item.append(mark, el("b", title), el("small", detail));
    item.disabled = !enabled;
    grid.append(item);
  }
  function botTile(title, detail, key) {
    const url = plan.links?.[key] || (key === "send" && plan.publish_url);
    if (botLink(url)) tile(title, key, detail, () => goToBot(title, url));
  }
  tile("История", "history", "Кто что менял", journal);
  tile("Сводка", "workload", "Даты и нагрузка", workload);
  if (plan.version) {
    if (hasMiniApp) {
      if (plan.status === "empty") tile("Сформировать график","form","Опрос, авто или файл",openFormation);
      if (plan.status === "draft") tile("Архивировать черновик","history","Убрать из работы и сохранить в истории",()=>{
        if (operations.length) {
          dialog("Есть несохранённые правки",el("p","Сохраните изменения перед архивированием черновика."),
            backButton("К параметрам",settings,"wide"));
          return;
        }
        if (!canLeaveForms()) return;
        location.assign("app?"+new URLSearchParams({service,month,page:"more",panel:"archive"}));
      });
      tile("Даты задач","form","Дни и назначения месяца",()=>taskDates());
    }
    tile("Замены", "repl", plan.has_approved ? "В действующем графике" : "После утверждения графика",
      openReplacements, !!plan.has_approved);
  } else {
    botTile("Замены", "В действующем графике", "repl");
  }
  tile("Картинка", "picture", plan.status === "empty" ? "Графика пока нет" : "Сохранённая версия",
    () => run({action: "picture", version: plan.version}, picture), plan.status !== "empty");
  if (plan.version) {
    const load = show => run({action: "settings", version: plan.version}, result => show(result));
    tile("Тексты", "texts", "Опрос и график", () => load(textPreferences));
    tile("Вид", "view", "Формат отправки", () => load(viewPreferences));
    tile("Опрос", "poll", "Сроки, дни и нагрузка", () => load(pollPreferences));
    if (teamEnabled) {
      tile("Команда", "team", "Карточки участников", () => openTeam());
    }
  } else {
    // Older, unversioned schedules cannot use the transactional settings API.
    botTile("Тексты", "Шаблоны бота", "texts");
    botTile("Вид", "Формат отправки", "view");
  }
  if (plan.version) {
    const ready = plan.has_approved && !!(plan.publication?.telegram || plan.publication?.max);
    tile("Публикация", "send", ready ? "Предпросмотр и отправка" :
      plan.has_approved ? "Подключите чат" : "После утверждения графика", () => publicationForm(), !!ready);
  } else if (plan.has_approved === false && botLink(plan.links?.view)) {
    tile("Публикация", "send", "После утверждения графика", null, false);
  } else {
    botTile("Публикация", "Предпросмотр в боте", "send");
  }
  if (assemblyMode() && !plan.scopes) tile("Кто может назначать","team","Доступ по задачам",
    () => operations.length ? dialog("Сохраните правки", el("p","Сначала сохраните черновик."), backButton("К графику",closeModal)) : accessForm());
  dialog("Информация и параметры", el("h3", plan.service.name + " · " + monthName()),
    el("small",plan.status==="draft"?"Черновик":plan.status==="approved"?"Утверждённый график":"Пока нет графика"),
    grid, actions(backButton(parentPage?"Назад":"К графику", returnToParent, "wide")));
}

function segmented(label, choices, current, onSelect) {
  const bar = el("div", "", "segments");
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", label);
  const items = choices.map(([key,title]) => button(title, () => {
    paint(key);
    onSelect(key);
  }));
  function paint(value) {
    items.forEach((item,i) => item.setAttribute("aria-pressed", String(choices[i][0] === value)));
  }
  bar.append(...items);
  paint(current);
  return bar;
}

function segmentsFor(input, label, options) {
  input.hidden = true;
  return segmented(label, options, input.value, value => {
    input.value = value;
    input.dispatchEvent(new Event("change", {bubbles:true}));
  });
}

function channelBadges() {
  const row = el("div", "", "destinations");
  for (const [channel,title] of [["telegram","Telegram"],["max","MAX"]]) {
    const status = plan.publication?.[channel];
    if (status) row.append(el("span",title + " · " + plan.service.name,channel));
  }
  return row;
}

function initialsBadge(name) {
  return el("span", name.trim().split(/\s+/).slice(0,2).map(p=>Array.from(p)[0]).join("").toUpperCase(),"initials");
}

function publicationForm(origin = modal.open ? snapshotDialog() : closeModal) {
  if (operations.length) {
    dialog("Есть несохранённые правки", el("p", "Сохраните черновик или отмените правки перед публикацией. В чат попадёт только утверждённая версия."),
      button("К графику", closeModal));
    return;
  }
  const box = el("textarea");
  box.maxLength = 1000;
  box.rows = 4;
  box.value = publicationDraft.extra;
  const position = preferenceSelect("Разовый текст", publicationDraft.after ? "after" : "before",
    [["before", "До графика"], ["after", "После графика"]]);
  box.placeholder = "Например, встречаемся в 10 утра";
  const initialView = plan.publication_view || {format:plan.publication_format || "text",show_changes:true,update:"edit",switch:"replace"};
  const saved = publicationDraft.version === plan.version ? publicationDraft : {};
  const view = {...(saved.view || initialView)};
  let heading = saved.heading || plan.publication_heading ||
    (Object.values(plan.publication || {}).some(v => v && v !== "Ещё не отправляли") && view.show_changes ? "updated" : "initial");
  const headingBar = segmented("Статус в заголовке", [["initial","Подготовлен"],["updated","Обновлён"]],
    heading, value => { heading = value; });
  const positionBar = segmentsFor(position.input,"Разовый текст",[["before","До графика"],["after","После графика"]]);
  const positionBox = el("div");
  positionBox.append(position.field,el("b","Разовый текст"),positionBar);
  const formatBox = el("div");
  function formats() {
    positionBox.hidden = view.format !== "text";
    formatBox.replaceChildren(el("b","Формат отправки"),segmented("Формат отправки",
      [["text","Текст"],["png","Картинка"]],view.format, value => {
        view.format = value;
        positionBox.hidden = value !== "text";
      }));
  }
  formats();
  const read = () => ({extra:box.value, after:position.input.value === "after", heading, view:{...view}});
  const initial = JSON.stringify(read());
  const changes = preferenceCheck("Показывать изменения", view.show_changes);
  const update = preferenceSelect("При обновлении", view.update,
    [["edit","Редактировать сообщение"],["new","Отправить новое и удалить старое"]]);
  const change = preferenceSelect("При смене формата", view.switch,
    [["replace","Заменить прежний формат"],["add","Оставить оба"]]);
  changes.input.onchange = () => { view.show_changes = changes.input.checked; };
  update.input.onchange = () => { view.update = update.input.value; };
  change.input.onchange = () => { view.switch = change.input.value; };
  const appearance = button("Формат и обновление публикации", () => {
    const back = snapshotDialog();
    const previous = plan.publication_view;
    run({action: "settings", version: plan.version}, result => viewPreferences(result, "", () => {
      if (plan.publication_view !== previous && plan.publication_view) {
        Object.assign(view,plan.publication_view);
        changes.input.checked = view.show_changes;
        update.input.value = view.update;
        change.input.value = view.switch;
        formats();
      }
      back();
    }));
  }, "wide");
  const texts = button("Заголовок и общее сообщение", () => {
    const back = snapshotDialog();
    run({action: "settings", version: plan.version}, result => textPreferences(result, "", back));
  }, "wide");
  const leave = () => {
    const current = read();
    if (JSON.stringify(current) === initial) return origin();
    const resume = snapshotDialog();
    dialog("Закрыть подготовку?", el("p", "Текст останется в этой вкладке до обновления страницы. Ничего не отправится."),
      actions(backButton("Продолжить", resume), button("Сохранить и выйти", () => {
        publicationDraft = {...current,version:plan.version};
        origin();
      }, "primary")));
  };
  const label = el("label", "Свой текст только для этой отправки");
  label.append(box);
  const preview = button("Предпросмотр", () => {
    const data = {version:plan.version,extra:box.value};
    if (plan.publication_view || view.format !== initialView.format) data.view = {...view};
    if (plan.publication_heading || heading === "updated") data.heading = heading;
    if (view.format === "text" && read().after && data.extra.trim()) data.extra_after = true;
    const back = snapshotDialog();
    run({action: "publication_preview", ...data}, async result => {
      const blocks = [el("h3",plan.service.name+" · "+monthName()),
        el("p", result.action || "Утверждённый график", "sub"), channelBadges(),
        el("p","После подтверждения график будет опубликован во всех указанных каналах.","hint")];
      if (result.png) {
        const bytes = Uint8Array.from(atob(result.png), c => c.charCodeAt(0));
        const bitmap = await createImageBitmap(new Blob([bytes], {type: "image/png"}));
        try {
          if (!active()) return;
          const canvas = el("canvas");
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
          canvas.getContext("2d").drawImage(bitmap, 0, 0);
          const viewport = el("div", "", "picture");
          viewport.append(canvas);
          blocks.push(viewport);
        } finally { bitmap.close(); }
      }
      const channels = [["telegram","Telegram"],["max","MAX"]].filter(([key]) => key in result);
      const message = el("div","","channel-preview");
      function display(key) {
        const title = channels.find(([id])=>id===key)[1];
        message.className = "channel-preview " + key;
        message.replaceChildren(el("small",title+" · "+plan.service.name),el("p",result[key]));
      }
      if (channels.length) {
        if (channels.length > 1) blocks.push(segmented("Канал предпросмотра",channels,channels[0][0],display));
        display(channels[0][0]);
        blocks.push(message);
      }
      const send = button("Подтвердить отправку", () => {
        send.disabled = true;
        run({action: "publication_send", ...data, confirmation: result.confirmation}, answer => {
          publicationDraft = {extra: "", after: false};
          const lines = [];
          if (answer.channels.telegram) lines.push(el("p", "Telegram · " + answer.channels.telegram));
          if (answer.channels.max) lines.push(el("p", "MAX · " + answer.channels.max));
          if (answer.pin_failed) lines.push(el("p", "Не удалось закрепить график. Проверьте права бота.", "warn"));
          if (answer.unsent_notice) lines.push(
            el("p", "Изменения не дошли в чат. Скопируйте текст и перешлите участникам.", "warn"),
            el("p", answer.unsent_notice, "channel-preview"));
          if (answer.attention) lines.push(el("p", "Не удалось удалить прежние сообщения. Проверьте чаты.", "warn"));
          dialog("Публикация · " + monthName(), ...lines, button("Обновить график", () =>
            run({action: "load"}, fresh => install(fresh)), "primary"));
        });
      }, "primary");
      dialog("Предпросмотр отправки", ...blocks,
        actions(backButton("К настройкам", back), send));
    });
  }, "primary");
  const policy = preferenceGroup("Как обновлять публикацию",
    ...(plan.publication_view ? [changes.field, update.field, change.field, el("small","Только для этой отправки")] : []),
    appearance);
  const clear = button("Убрать разовый текст",()=>{box.value="";box.focus();},"link");
  const status = [...new Set(Object.values(plan.publication || {}).filter(Boolean))].join(" · ");
  texts.className = "wide publication-texts";
  texts.append(el("small",common() || "Заголовок графика и общий текст"));
  dialog("Публикация", el("h3",plan.service.name+" · "+monthName()),el("p",status,"sub"),
    channelBadges(), el("p","✓ Утверждённый график","tag ok"), formatBox, policy,
    el("b","Статус в заголовке"), headingBar, texts, label, positionBox, clear,
    actions(backButton("Назад", leave), preview));
}

function appendPublicationButton(buttons) {
  if (plan.version && plan.has_approved && (plan.publication?.telegram || plan.publication?.max)) {
    buttons.append(button("Подготовить отправку", () => publicationForm(), "primary"));
    return;
  }
  const url = plan.links?.send || plan.publish_url;
  if (botLink(url) && (plan.publication?.telegram || plan.publication?.max)) {
    buttons.append(button("Подготовить отправку в Telegram", () => goToBot("Публикация", url), "primary"));
  }
}

function approve(stopPoll) {
  const payload = {action: "approve", version: plan.version, operations, acknowledged_warnings: plan.warnings};
  if (plan.poll_open) {
    if (typeof stopPoll !== "boolean") {
      const options = el("div", "", "poll-decision");
      options.append(
        button("Утвердить и остановить опрос", () => approve(true), "primary wide"),
        button("Утвердить и оставить опрос открытым", () => approve(false), "wide"),
        backButton("Назад к проверке", snapshotDialog(), "link wide"));
      dialog("Остановить опрос?", el("p", plan.service.name + " · " + monthName(), "sub"), pollAlert(),
        el("p", "Если остановить опрос, все полученные ответы сохранятся. Если оставить его открытым, новые ответы не изменят утверждённый график."),
        el("p", "Черновик станет действующим графиком без отправки в чат. Отдельного черновика не останется.", "sub"), options);
      return;
    }
    payload.stop_poll = stopPoll;
  }
  run(payload, result => {
    const message = result.poll_stop_failed
      ? "График утверждён. Бот больше не принимает ответы, но не смог остановить опрос в Telegram."
      : stopPoll === true ? "Опрос остановлен. Ответы сохранены."
      : stopPoll === false ? "Опрос остался открытым." : "";
    install(result, [], "График утверждён без публикации.");
    const buttons = actions(button("Не отправлять", closeModal));
    appendPublicationButton(buttons);
    dialog("График утверждён", publication(),
      ...(message ? [el("p", message, result.poll_stop_failed ? "warn" : "sub")] : []),
      el("p", "График не отправлен в чаты. Предпросмотр доступен в параметрах графика."),
      buttons);
  });
}

function review() {
  const buttons = actions(button("Вернуться к правкам", closeModal));
  if (!plan.errors.length) {
    const label = plan.poll_open ? (plan.warnings.length ? "Принять и продолжить" : "Продолжить")
      : "К утверждению";
    buttons.append(button(label, () => {
      if (plan.poll_open) return approve();
      const back = snapshotDialog();
      dialog("Утвердить график?", el("p", plan.service.name + " · " + monthName()),
        el("p", "Черновик станет действующим графиком для напоминаний. Отдельного черновика не останется. В чат ничего не отправится."),
        actions(backButton("К проверке", back),
          button(plan.warnings.length ? "Принять предупреждения и утвердить" : "Утвердить", approve, "primary")));
    }, "primary"));
  }
  const poll = [];
  if (plan.poll_open) {
    const alert = pollAlert();
    if (!plan.errors.length) alert.append(el("small", "На следующем шаге выберите, остановить ли опрос."));
    poll.push(alert);
  }
  dialog("Проверка графика", el("h3",monthName()), ...poll, checks(),
    ...reviewAssignments(), ...(common() ? [note()] : []),
    el("p", plan.errors.length ? "Пока есть ошибки, можно сохранить черновик и исправить его позже."
      : "График станет действующим для напоминаний. Если включено автообновление, уже отправленные напоминания могут измениться. Публикации и закрепления останутся прежними."),
    buttons);
}

function createDraft(day, task) {
  run({action:"create",version:plan.version}, result => {
    closeModal();
    install(result, [], "Черновик создан. Действующий график не изменился.");
    if (day) slotNodes.get(slotKey(day,task))?.scrollIntoView({block:"center"});
  });
}

function versionSelector(draft) {
  const host = byId("versions");
  host.replaceChildren();
  host.hidden = !hasMiniApp || !draft || !plan.has_approved;
  byId("status").hidden = !host.hidden;
  if (host.hidden) return;
  const hiddenWhileReading = ["publication","transfers","changes","dock","undo","settings","buttons","poll-status"];
  const choose = (approved, snapshot) => {
    clearSelection();
    for (const id of hiddenWhileReading) {
      byId(id).hidden = approved || previous[id];
    }
    byId("info").textContent = approved ? "Для напоминаний используется эта версия. Черновик сохранён в форме." : message;
    approvedButton.setAttribute("aria-pressed",String(approved));
    draftButton.setAttribute("aria-pressed",String(!approved));
    renderSheet(!approved,snapshot);
  };
  const message = byId("info").textContent;
  const previous = Object.fromEntries(hiddenWhileReading.map(id=>[id, byId(id).hidden]));
  const approvedButton = button("Утверждён", () => {
    if (approvedButton.getAttribute("aria-pressed") === "true") return;
    run({action:"load", approved_view:true, version:plan.version}, result => {
      if (result.version !== plan.version || result.status !== "approved") return conflict(result);
      choose(true,result);
    });
  });
  const draftButton = button("Черновик", () => {
    if (draftButton.getAttribute("aria-pressed") !== "true") choose(false,plan);
  });
  approvedButton.setAttribute("aria-pressed","false");
  draftButton.setAttribute("aria-pressed","true");
  host.append(approvedButton,draftButton);
}

function render(message) {
  for (const id of ["publication","transfers","settings","buttons"]) byId(id).hidden = false;
  const draft = plan.status === "draft";
  if (plan.scopes) {
    byId("settings").hidden = true;
    byId("publication").hidden = true;
    if (!filterTask && plan.scopes.length === 1 && !hintsContext) filterTask = plan.scopes[0];
  }
  if (!draft) automatic.clear();
  byId("workspace").hidden = false;
  byId("loading").hidden = true;
  byId("refresh").hidden = false;
  byId("path").textContent = plan.service.name + "　›　График";
  const title = monthName();
  byId("month").textContent = title[0].toLocaleUpperCase("ru") + title.slice(1);
  byId("status").className = draft ? "tag" : "tag ok";
  byId("status").textContent = {draft: "Черновик", approved: "Утверждён", empty: "Нет графика"}[plan.status];
  const source = byId("source");
  source.textContent = {poll: "Создан через опрос", auto: "Создан автоматически", excel: "Создан из файла"}[plan.source] || "";
  source.hidden = plan.status === "empty" || !source.textContent;
  if (service === "assembly" && hasMiniApp) byId("quick-create")?.remove();
  if (assemblyMode() && !draft && !plan.read_only && !plan.scopes) {
    const quick = button("Создать черновик", () => createDraft(), "link");
    quick.id = "quick-create";
    byId("undo").before(quick);
  }
  const poll = byId("poll-status");
  poll.hidden = !plan.poll_open || !!plan.scopes;
  poll.replaceChildren(...(plan.poll_open ? [pollAlert(hasMiniApp ? openFormation : null)] : []));
  byId("undo").disabled = !operations.length;
  byId("undo").hidden = !draft || !operations.length;
  byId("common").textContent = common() || "Не добавлено";
  byId("channels").replaceChildren(...publication().children);
  const transfers = byId("transfers");
  transfers.replaceChildren();
  if (draft && plan.transfers?.length) {
    transfers.append(el("p", "В действующем графике есть другие замены."),
      button("Сравнить и перенести замены", transfer));
  }
  renderSheet(draft);
  const panel = byId("changes");
  panel.hidden = !draft && !plan.errors.length;
  const count = plan.errors.length + plan.warnings.length;
  const details = el("details");
  details.open = !mobile.matches || !draft;
  details.append(el("summary", "Проверка · " + (count ? "Внимание — " + count : "В порядке")), checks());
  if (draft) details.append(el("hr"), ...reviewAssignments());
  panel.replaceChildren(details);
  const buttons = byId("buttons");
  buttons.replaceChildren();
  footer.hidden = plan.status === "empty";
  if (draft) {
    const save = button("Сохранить черновик", () => run({action: "save", version: plan.version, operations},
      result => install(result, [], "Черновик сохранён. В чаты ничего не отправлено.")));
    save.disabled = !operations.length;
    if (!hasMiniApp || operations.length) buttons.append(save);
    if (hasMiniApp && !assemblyMode()) {
      const selector = "#sheet button.required-seat";
      const vacancies = document.querySelectorAll(selector).length;
      if (vacancies) buttons.append(button("Заполнить места · " + vacancies + " →", () => {
        const seat = document.querySelector(selector);
        if (!seat) return;
        seat.scrollIntoView({block:"center"});
        seat.focus();
        seat.click();
      }, "link fill-seats"));
    }
    if (assemblyMode() && !plan.scopes && !operations.length)
      buttons.append(button("Удалить черновик", () => prepareMonth("archive"), "link danger"));
    if (!plan.scopes) buttons.append(button("Проверить и утвердить", review, "primary"));
  } else if (plan.status === "approved" && !plan.scopes) {
    if (!plan.read_only && !assemblyMode()) buttons.append(button("Создать черновик", () => createDraft()));
    appendPublicationButton(buttons);
  }
  if (plan.scopes && !operations.length) footer.hidden = true;
  byId("info").textContent = message || (operations.length ? "Есть несохранённые правки"
    : draft ? "Черновик не используется для напоминаний" : "Напоминания используют утверждённый график");
  versionSelector(draft);
  if (tg.isVersionAtLeast?.("6.2")) {
    if (operations.length) tg.enableClosingConfirmation?.();
    else tg.disableClosingConfirmation?.();
  }
}

function refresh() {
  const load = () => run({action: "load"}, async (result, signal) => {
    install(result);
    const panel = result.scopes ? null : initialPanel;
    initialPanel = null;
    if (panel === "settings") settings();
    if (panel === "dates") {
      const info = await post({action:"info"},signal,"app-api");
      if (active()) taskDates(null, info);
    }
    if (panel === "texts" || panel === "view") {
      const data = await post({action:"settings",version:plan.version},signal);
      if (active()) (panel==="texts" ? textPreferences : viewPreferences)(data);
    }
    if (panel === "poll" && plan.version) {
      const data = await post({action: "settings", version: plan.version}, signal);
      if (active()) pollPreferences(data);
    }
  });
  if (operations.length) {
    dialog("Обновить график?", el("p", "Несохранённые правки будут потеряны."),
      actions(button("Вернуться", closeModal), button("Обновить", load, "danger")));
  } else {
    load();
  }
}

for (const [id, handler] of [["refresh", refresh], ["undo", undo], ["template", template], ["settings", settings]]) {
  byId(id).addEventListener("click", () => { if (!request && active()) handler(); });
}
drawer.addEventListener("cancel", event => {
  event.preventDefault();
  if (!request && active()) clearSelection();
});
modal.addEventListener("cancel", event => {
  event.preventDefault();
  if (!request && active()) dismissDialog();
});
mobile.addEventListener("change", () => {
  if (active() && plan && !byId("dock").hidden) clearSelection();
});
window.addEventListener("pageshow", active);
document.addEventListener("visibilitychange", active);
tg?.ready();
tg?.expand();
refresh();

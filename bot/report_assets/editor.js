"use strict";

const tg = window.Telegram?.WebApp;
const query = new URLSearchParams(location.search);
const service = query.get("service");
const month = query.get("month");
const expires = (Number(new URLSearchParams(tg?.initData).get("auth_date")) + 900) * 1000;
const mobile = matchMedia("(max-width: 760px)");
const byId = id => document.getElementById(id);
const modal = byId("modal");
const drawer = byId("drawer");
const footer = document.querySelector("footer");
const palette = new Map();
const assignmentNodes = new Map();
const slotNodes = new Map();
let initialSettings = query.get("panel") === "settings";
let mostDaysFirst = true;
let plan;
let operations = [];
let people;
let request;
let locked = false;
let expiryTimer;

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

function closeModal() {
  modal.close();
  modal.replaceChildren();
}

function dialog(title, ...items) {
  const row = el("div", "", "row dialog-title");
  const heading = el("h2", title);
  heading.id = "modal-heading";
  const close = closeButton(closeModal);
  row.append(heading, close);
  modal.replaceChildren(row, ...items);
  if (!modal.open) modal.showModal();
  else close.focus({preventScroll: true});
  modal.scrollTop = 0;
}

function lock() {
  locked = true;
  request?.abort();
  clearTimeout(expiryTimer);
  operations = [];
  plan = people = null;
  assignmentNodes.clear();
  slotNodes.clear();
  modal.replaceChildren();
  drawer.replaceChildren();
  footer.replaceChildren();
  document.body.replaceChildren();
  const main = el("main");
  main.append(el("h1", "Редактор графика"),
    el("p", "Доступ закрыт. Откройте редактор заново из личного чата с ботом под учётной записью администратора служения."));
  document.body.append(main);
}

function active() {
  if (locked) return false;
  if (!tg?.initData || !service || !/^\d{4}-(0[1-9]|1[0-2])$/.test(month) || !(expires > Date.now())) {
    lock();
    return false;
  }
  clearTimeout(expiryTimer);
  expiryTimer = setTimeout(active, Math.min(900000, expires - Date.now()));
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
    if (error.status === 409 && endpoint === "editor-api") {
      try {
        const fresh = await post({action: "load"}, request.signal);
        if (active()) conflict(fresh);
        return;
      } catch {
        if (!active()) return;
      }
    }
    const message = error.validation || (payload.action === "picture"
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
      if (area === byId("dock") && mobile.matches) {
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

function datesFor(key, previous = false) {
  const source = previous ? plan.previous_dates : plan.current_dates;
  const list = source && Object.hasOwn(source, key) ? source[key] : [];
  return [...new Set(list)].sort();
}

function dateHints(key) {
  const previous = datesFor(key, true).map(date).join(", ");
  const current = datesFor(key).map(date).join(", ");
  const hints = el("span", "", "hints");
  hints.append(el("small", "Ранее: " + (plan.previous_dates == null ? "Нет данных" : previous || "—")),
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
      title.append(el("b", name), el("span", daysLabel(current.length), "tag ok"));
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
  dialog("Сводка · " + monthName(), sort,
    el("p", "Нажмите дату выбранного месяца, чтобы найти назначение. Две задачи в один день считаются одним днём.", "sub"),
    list, button("К параметрам", settings, "wide"));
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
          list, more, button("К параметрам", settings, "wide"));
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

async function picture({png}) {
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
    dialog("Картинка · " + monthName(),
      el("p", (plan.status === "draft" ? "Сохранённый черновик." : "Утверждённый график.") +
        (operations.length ? " Несохранённые правки не показаны." : "") + " В чаты ничего не отправлено.",
      operations.length ? "warn" : "sub"), actions(button("К параметрам", settings), zoom), viewport);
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
const assignments = (slots, day, task) => slots?.[day]?.[task] ?? [];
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
  const log = el("div", "", "logs");
  if (!plan.has_approved) {
    for (const day of plan.dates) {
      for (const {name: task} of plan.tasks) {
        const keys = assignments(plan.slots, day, task);
        const groups = new Map();
        for (const key of keys) {
          const period = plan.person_periods?.[day]?.[task]?.[key] || plan.days?.[day]?.[task] || date(day);
          if (!groups.has(period)) groups.set(period, []);
          groups.get(period).push(key);
        }
        if (!keys.length) groups.set(plan.days?.[day]?.[task] || date(day), []);
        for (const [period, assigned] of groups) {
          log.append(el("p", period + " · " + task + " — " + (assigned.length ? names(assigned) : "Свободное место")));
        }
      }
    }
    return [el("b", "Назначения"), log];
  }
  if (!plan.changes.length) log.append(el("p", "Назначения без изменений.", "sub"));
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
      log.append(line);
    }
    const oldOrder = before.filter(key => after.includes(key));
    const newOrder = after.filter(key => before.includes(key));
    for (const key of newOrder) {
      if (previous(key) === current(key)) continue;
      log.append(el("p", prefix(current(key)) + nameOf(key) + " · вместо " + previous(key)));
    }
    if (newOrder.some((key, index) => key !== oldOrder[index])) {
      const periods = new Set(after.map(current));
      log.append(el("p", heading(periods) + "Новый порядок: " + label(after, current, periods)));
    }
  }
  return [el("b", "Изменения к действующему графику"), log];
}

function checks() {
  const log = el("div", "", "logs");
  for (const error of plan.errors) log.append(el("p", error, "error"));
  for (const warning of plan.warnings) log.append(el("p", warning, "warn"));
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
  if (initialSettings) {
    initialSettings = false;
    settings();
  }
}

function change(op) {
  const pending = [...operations, op];
  run({action: "preview", version: plan.version, operations: pending}, result => {
    const added = result.warnings.filter(item => !plan.warnings.includes(item));
    if (added.length && op.op !== "remove") {
      dialog("Проверить назначение", ...added.map(item => el("p", item, "warn")),
        actions(button("Назад", closeModal), button("Принять изменения", () => install(result, pending), "primary")));
    } else {
      install(result, pending);
    }
  });
}

function undo() {
  const pending = operations.slice(0, -1);
  run({action: "preview", version: plan.version, operations: pending}, result => install(result, pending));
}

function template() {
  const label = el("label", "Текст шаблона");
  const text = el("textarea");
  text.maxLength = 800;
  text.value = plan.template || "";
  label.append(text);
  dialog("Общее сообщение", el("p", "Для всех месяцев служения «" + plan.service.name +
    "». Появится после заголовка в Telegram и MAX."), label,
    el("small", "Поля — {service_name} и {month}. Очистите поле, чтобы убрать общий текст."),
    el("p", "Изменятся только следующие публикации. Старые сообщения и черновик сохранятся.", "warn"),
    actions(button("Отмена", closeModal), button("Сохранить шаблон", () => {
      run({action: "template", template: text.value.trim(), version: plan.version}, result => {
        install({...plan, template: result.template, version: result.version}, operations,
          "Шаблон сохранён для всех месяцев. Черновик не изменён.");
      });
    }, "primary")));
}

function transfer() {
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
  dialog("Замены в действующем графике", label, rows, actions(button("Назад", closeModal), apply));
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
  const roles = plan.tasks.filter(role => role.enabled !== false && (selected || role.name === task));
  for (const other_day of plan.dates) {
    for (const {name: other_task} of roles) {
      const assigned = assignments(plan.slots, other_day, other_task);
      if (assigned.includes(person)) continue;
      for (const other_person of assigned) {
        if (selected && other_person !== selected) continue;
        if (current.includes(other_person) || !people.get(other_person)?.in_roster) continue;
        const label = personPeriod(plan, other_day, other_task, other_person) + " · " +
          other_task + " · " + nameOf(other_person);
        other.append(new Option(label, String(pairs.length)));
        const pair = {day, task, person, other_day, other_person};
        pairs.push(other_task === task ? {...pair, op: "swap"} :
          {...pair, op: "swap_tasks", other_task, confirm_cross_task: true});
      }
    }
  }
  const title = "Обмен · " + task;
  if (!pairs.length || !people.get(person)?.in_roster || !roles.some(role => role.name === task)) {
    const reason = selected ? "Нет подходящего назначения для обмена с выбранным участником. Можно выбрать «Заменить»."
      : "Нет пары для обмена по этой задаче.";
    dialog(title, el("p", reason), button("Назад", closeModal));
    return;
  }
  const field = el("label", selected ? "Выберите назначение для обмена" :
    "С кем поменять " + nameOf(person) + " за " + personPeriod(plan, day, task, person) + "?");
  field.append(other);
  field.hidden = pairs.length === 1;
  const review = el("div");
  let prepared;
  const confirm = button("Подтвердить обмен", () => {
    if (prepared && prepared.pair === pairs[other.value]) install(prepared.result, prepared.pending);
  }, "primary");
  function show() {
    modal.querySelector("[role=alert]")?.remove();
    prepared = null;
    confirm.disabled = true;
    const pair = pairs[other.value];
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
      prepared = {result, pending, pair};
      confirm.disabled = false;
    }).finally(() => {
      if (!prepared && review.isConnected) review.replaceChildren(button("Повторить проверку", show));
    });
  }
  other.addEventListener("change", show);
  dialog(title, field, review, el("p", "Остальные задачи сохранятся.", "sub"),
    actions(button("Назад", closeModal), confirm));
  show();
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
    actions(button("Назад", closeModal), button("Сохранить и продолжить", () => {
      run({action: "save", version: plan.version, operations}, async (result, signal) => {
        install(result, [], "Черновик сохранён.");
        const available = await post({action: "create_options"}, signal, "team-api");
        if (active()) memberForm(available, day, task, person);
      });
    }, "primary")));
}

function memberForm(options, day, task, person) {
  if (!options.tasks.length) {
    dialog("Добавить в служение", el("p", "В служении нет активных задач. Проверьте их в боте."),
      button("Назад", closeModal));
    return;
  }
  const existing = options.existing || [];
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
  function filter() {
    matches.replaceChildren();
    for (const item of existing) {
      if (!normalized([item.local_name, item.service_name, ...item.tasks].join(" ")).includes(normalized(search.value))) continue;
      const choose = button(item.local_name, () => {
        source = item;
        selected.replaceChildren(el("b", item.local_name), el("p", item.service_name + " · " + item.tasks.join(", "), "sub"),
          button("Выбрать другого", () => selectMode(true), "link"));
        selected.hidden = false;
        short.hidden = roles.hidden = limitField.hidden = false;
        directory.hidden = true;
        submitExisting.hidden = false;
      }, "wide");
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
    const previous = [...modal.childNodes];
    const back = () => {
      modal.replaceChildren(...previous);
      modal.scrollTop = 0;
    };
    const sameName = !source && (options.names || []).some(value => normalized(value) === normalized(fullName));
    const separate = el("input");
    separate.type = "checkbox";
    const warning = el("label", "", "warn");
    warning.append(separate, " В других служениях есть тёзки. Я проверил, это другой человек.");
    const confirm = button(source ? "Добавить" : "Записать", () => {
      if (sameName && !separate.checked) return;
      if (sameName) payload.separate = true;
      run(payload, (result, signal) => memberCreated(result, bind, day, task, person, signal), "team-api");
    }, "primary");
    confirm.disabled = sameName;
    separate.addEventListener("change", () => { confirm.disabled = !separate.checked; });
    dialog(source ? "Добавить в служение?" : "Записать нового?", el("h3", fullName),
      el("p", plan.service.name + " · " + payload.tasks.join(", ")),
      ...(payload.short_name ? [el("p", "Имя в служении · " + payload.short_name)] : []),
      el("p", payload.month_max ? "Лимит за месяц · " + daysLabel(payload.month_max) : "Лимит по служению"),
      ...(sameName ? [warning] : []),
      el("p", source ? "Запись в служении «" + source.service_name + "» останется без изменений." :
        bind ? "После записи откроется личный чат бота. Нажмите «Выбрать пользователя» и подтвердите аккаунт. Одноразовая ссылка действует 10 минут только для вас."
        : "Участник будет записан без Telegram. Привязка доступна позже в «Команде».", "sub"),
      actions(button("К форме", back), confirm));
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
  dialog("Добавить в служение", el("p", plan.service.name + " · " + date(day) + " · " + task, "sub"),
    ...(existing.length ? [actions(addNew, addExisting)] : [el("h3", "Записать нового")]),
    directory, selected, full, short, roles, limitField, alert, prompt, decision, submitExisting);
}

async function memberCreated(result, bind, day, task, person, signal) {
  if (bind && openBot(result.telegram?.link)) return;
  const resume = fresh => {
    install(fresh);
    const role = plan.tasks.find(item => item.name === task);
    const row = assignments(plan.slots, day, task);
    const candidate = plan.people.find(item => item.membership_id != null && item.membership_id === result.membership_id);
    const target = slotNodes.get(slotKey(day, task, person));
    if (plan.status !== "draft" || !role || !target || !candidate || row.includes(candidate.key)) {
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

function edit(target, day, role, person, candidate) {
  const task = role.name;
  const assigned = assignments(plan.slots, day, task);
  const add = person === undefined;
  const over = add && role.max != null && assigned.length >= role.max;
  const context = actual(day, task) + " · " + task;
  if (over && role.strict_max) {
    dialog("Лимит задачи", el("p", context + ". Выберите имя для замены. Добавить ещё одного человека нельзя."),
      button("К графику", closeModal));
    return;
  }
  document.querySelector(".chosen")?.classList.remove("chosen");
  target.classList.add("chosen");
  const box = el("div", "", mobile.matches ? "" : "panel pad");
  const title = el("div", "", "row");
  title.append(el("div", context, "label"), closeButton(clearSelection));
  const field = el("label", add ? "Участник" : "Заменить на");
  const search = el("input");
  search.type = "search";
  search.autocomplete = "off";
  search.placeholder = "Поиск по имени";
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
        actions(button("Назад", closeModal), button("Добавить сверх лимита", () =>
          change({op: "add", day, task, new_person: key, over_limit: true}), "primary")));
    } else {
      change(add ? {op: "add", day, task, new_person: key} : {op: "replace", day, task, person, new_person: key});
    }
  }, "primary wide");
  function filter() {
    choices.replaceChildren();
    confirm.disabled = true;
    const term = search.value.toLocaleLowerCase("ru").trim();
    const groups = [el("fieldset"), el("fieldset"), el("fieldset"), el("fieldset")];
    const titles = ["Добавлен в служение", "Назначена задача «" + task + "»", "Остальные участники служения", "Вне состава"];
    groups.forEach((group, i) => group.append(el("legend", titles[i])));
    for (const user of plan.people) {
      if (assigned.includes(user.key) || !user.name.toLocaleLowerCase("ru").includes(term)) continue;
      const label = el("label");
      const option = el("input");
      option.type = "radio";
      option.name = "person";
      option.value = user.key;
      option.disabled = user.in_roster === false;
      option.checked = !option.disabled && user.key === selectedKey;
      if (option.checked) confirm.disabled = false;
      const text = el("span", user.name);
      text.append(el("small", candidateDetails(user, day, task)));
      label.append(option, text);
      groups[option.disabled ? 3 : user.key === candidate ? 0 : user.tasks.includes(task) ? 1 : 2].append(label);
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
  search.addEventListener("input", filter);
  choices.addEventListener("change", event => {
    selectedKey = event.target.value;
    if (exchange) exchange.textContent = swapLabel;
    confirm.disabled = false;
  });
  filter();
  box.append(title, el("h2", add ? "Выберите участника" : nameOf(person)));
  if (query.get("team") === "1") {
    box.append(button("+ Добавить в служение", () => addMember(day, task, person), "wide link"));
  }
  box.append(field, choices, confirm);
  if (!add) {
    box.append(el("hr"), exchange,
      button("Снять с задачи", () => dialog("Снять с задачи?", el("p", context + " · " + nameOf(person)),
        el("p", "Остальные назначения сохранятся."), actions(button("Назад", closeModal),
          button("Снять", () => change({op: "remove", day, task, person}), "danger"))), "link danger wide"));
  }
  if (mobile.matches) {
    drawer.replaceChildren(box);
    drawer.showModal();
  } else {
    byId("dock").replaceChildren(box);
    document.querySelector("aside").scrollTop = 0;
    search.focus({preventScroll: true});
  }
}

const slotKey = (day, task, person) => JSON.stringify([day, task, person]);

function renderSheet(draft) {
  const sheet = byId("sheet");
  const dates = byId("dates");
  dates.replaceChildren();
  sheet.replaceChildren();
  assignmentNodes.clear();
  slotNodes.clear();
  if (plan.status === "empty") {
    const text = el("div", "", "panel pad");
    text.append(el("h2", "Графика на месяц пока нет"),
      el("p", "Откройте «График» в боте. Составьте график по опросу, загрузите его с Яндекс Диска или выберите «Авто». Затем обновите страницу."));
    sheet.append(text);
    return;
  }
  for (const role of plan.tasks) {
    // Limit sheet accents to validated colours. No markup or inline styles.
    if (/^#[0-9a-f]{6}$/i.test(role.color)) {
      const color = role.color;
      const style = document.querySelector("link[rel=stylesheet]").sheet;
      if (style && !palette.has(color)) {
        const className = "accent-" + color.slice(1);
        style.insertRule("." + className + " { box-shadow: inset 5px 0 " + color + " }");
        palette.set(color, className);
      }
    }
  }
  for (const day of plan.dates) {
    const section = el("section", "", "panel");
    const title = el("div", "", "row day");
    const vacancies = plan.tasks.reduce((n, role) =>
      n + Math.max(0, role.needed - assignments(plan.slots, day, role.name).length), 0);
    title.append(el("b", "Вс · " + date(day)),
      el("span", vacancies ? "Не хватает · " + vacancies : "В сборе", vacancies ? "tag" : "tag ok"));
    section.append(title);
    dates.append(button(date(day), () => section.scrollIntoView({block: "start"})));
    for (const role of plan.tasks) {
      const task = role.name;
      const keys = assignments(plan.slots, day, task);
      const row = el("div", "", draft ? "slot" : "slot read");
      const label = el("div", task, "role " + (palette.get(role.color) || ""));
      if (role.max > 1 || role.needed > 1 || keys.length > 1) {
        row.classList.add("multiple");
        label.append(el("small", keys.length + (role.max == null ? "" : " из " + role.max) + " · минимум " + role.needed,
          keys.length < role.needed ? "tag" : "tag ok"));
      }
      const when = actual(day, task);
      if (when !== "вс " + date(day)) label.append(el("small", when));
      const fields = el("div");
      function slot(person, optional = false) {
        const empty = person === undefined;
        const text = empty ? (optional ? "По необход." : "Свободно") : nameOf(person);
        const item = draft ? button("", () => edit(item, day, role, person), "person") : el("div", "", "person");
        const changed = draft && plan.has_approved && !assignments(plan.approved, day, task).includes(person);
        const value = el("span", "", "person-value");
        value.append(el("b", text, empty ? optional ? "change" : "danger" : changed ? "change" : ""));
        if (empty) {
          if (draft) item.append(el("span", "+", "empty-icon"));
          item.classList.add("vacancy");
        } else {
          value.append(dateHints(person));
          const actualDay = plan.slot_dates?.[day]?.[task]?.[person] || day;
          const key = workKey(person, actualDay);
          if (!assignmentNodes.has(key)) assignmentNodes.set(key, []);
          assignmentNodes.get(key).push(item);
          if (!draft) item.tabIndex = -1;
        }
        slotNodes.set(slotKey(day, task, person), item);
        item.append(value);
        if (draft) {
          item.setAttribute("aria-label", when + " · " + task + " · " + text);
          item.append(el("small", "⌄", "chevron"));
        }
        fields.append(item);
      }
      keys.forEach(key => slot(key));
      for (let i = keys.length; i < role.needed; i++) slot();
      if (!fields.childElementCount || Math.max(keys.length, role.needed) < role.max) slot(undefined, true);
      row.append(label, fields);
      if (draft) {
        const plus = button("+", () => edit(plus, day, role), "add");
        plus.setAttribute("aria-label", "Добавить · " + when + " · " + task);
        if (!slotNodes.has(slotKey(day, task))) slotNodes.set(slotKey(day, task), plus);
        if (row.classList.contains("multiple")) label.append(plus);
        else row.append(plus);
      }
      section.append(row);
      for (const issue of plan.issues || []) {
        if (issue.day === day && issue.task === task) {
          section.append(el("p", issue.text, issue.level === "error" ? "error" : "warn"));
        }
      }
    }
    sheet.append(section);
  }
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
      button("К параметрам", settings));
  };
  if (!operations.length) return open();
  dialog("Перейти в Telegram?", el("p", title + " · " + plan.service.name + " · " + monthName()),
    el("p", "При закрытии редактора несохранённые правки будут потеряны. Вернитесь к графику, чтобы сохранить черновик.", "warn"),
    actions(button("К графику", closeModal), button("Уйти без сохранения", open, "danger")));
}

function settings() {
  const grid = el("div", "", "settings-grid");
  const icons = {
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
  botTile("Замены", "В действующем графике", "repl");
  tile("Картинка", "picture", plan.status === "empty" ? "Графика пока нет" : "Сохранённая версия",
    () => run({action: "picture", version: plan.version}, picture), plan.status !== "empty");
  botTile("Тексты", "Шаблоны бота", "texts");
  botTile("Вид", "Формат отправки", "view");
  if (plan.has_approved === false && botLink(plan.links?.view)) {
    tile("Публикация", "send", "После утверждения графика", null, false);
  } else {
    botTile("Публикация", "Предпросмотр в боте", "send");
  }
  dialog("Информация и параметры", el("p", plan.service.name + " · " + monthName(), "sub"),
    grid, button("К графику", closeModal, "wide"));
}

function appendPublicationButton(buttons) {
  const url = plan.links?.send || plan.publish_url;
  if (botLink(url) && (plan.publication?.telegram || plan.publication?.max)) {
    buttons.append(button("Подготовить отправку в Telegram", () => goToBot("Публикация", url), "primary"));
  }
}

function approve() {
  run({action: "approve", version: plan.version, operations, acknowledged_warnings: plan.warnings}, result => {
    install(result, [], "График утверждён. В чаты ничего не отправлено.");
    const buttons = actions(button("Не отправлять", closeModal));
    appendPublicationButton(buttons);
    dialog("График утверждён", publication(),
      el("p", "В чаты ничего не отправлено. Предпросмотр можно открыть и позднее через «График → Отправить» в боте."),
      buttons);
  });
}

function review() {
  const buttons = actions(button("Вернуться к правкам", closeModal));
  if (!plan.errors.length) {
    buttons.append(button(plan.warnings.length ? "Принять предупреждения и утвердить" : "Утвердить", approve, "primary"));
  }
  dialog("Проверка · " + monthName(), checks(),
    ...reviewAssignments(), note(),
    el("p", plan.errors.length ? "Пока есть ошибки, можно сохранить черновик и исправить его позже."
      : "График станет действующим для напоминаний. Если включено автообновление, уже отправленные напоминания могут измениться. Публикации и закрепления останутся прежними."),
    buttons);
}

function render(message) {
  const draft = plan.status === "draft";
  byId("workspace").hidden = false;
  byId("loading").hidden = true;
  byId("refresh").hidden = false;
  byId("path").textContent = plan.service.name + "　›　График";
  const title = monthName();
  byId("month").textContent = title[0].toLocaleUpperCase("ru") + title.slice(1);
  byId("status").className = draft ? "tag" : "tag ok";
  byId("status").textContent = {draft: "Черновик", approved: "Утверждён", empty: "Нет графика"}[plan.status];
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
    buttons.append(save, button("Проверить и утвердить", review, "primary"));
  } else if (plan.status === "approved") {
    if (!plan.read_only) buttons.append(button("Создать черновик", () => run({action: "create", version: plan.version},
      result => install(result, [], "Черновик создан. Действующий график не изменился."))));
    appendPublicationButton(buttons);
  }
  byId("info").textContent = message || (operations.length ? "Есть несохранённые правки"
    : draft ? "Черновик не используется для напоминаний" : "Напоминания используют утверждённый график");
  if (tg.isVersionAtLeast?.("6.2")) {
    if (operations.length) tg.enableClosingConfirmation?.();
    else tg.disableClosingConfirmation?.();
  }
}

function refresh() {
  const load = () => run({action: "load"}, result => install(result));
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
  if (!request && active()) closeModal();
});
mobile.addEventListener("change", () => {
  if (active() && plan) clearSelection();
});
window.addEventListener("pageshow", active);
document.addEventListener("visibilitychange", active);
tg?.ready();
tg?.expand();
refresh();

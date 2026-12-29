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
  const row = el("div", "", "row");
  const heading = el("h2", title);
  heading.id = "modal-heading";
  row.append(heading, closeButton(closeModal));
  modal.replaceChildren(row, ...items);
  if (!modal.open) modal.showModal();
  modal.scrollTop = 0;
}

function lock() {
  locked = true;
  request?.abort();
  clearTimeout(expiryTimer);
  operations = [];
  plan = people = null;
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

async function post(payload, signal) {
  const response = await fetch("editor-api", {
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
    if (response.status === 400) {
      // Only a validation message prepared by the editor API can be shown here.
      error.validation = (await response.json().catch(() => ({}))).error;
    }
    throw error;
  }
  return response.json();
}

// A response is always tied to one immutable list of unsaved operations.
async function run(payload, accept) {
  if (request || !active()) return;
  request = new AbortController();
  const timeout = setTimeout(() => request?.abort(), 30000);
  const controls = [document.querySelector("header"), byId("workspace"), footer, drawer, modal];
  for (const control of controls) control.inert = true;
  document.body.setAttribute("aria-busy", "true");
  try {
    const result = await post(payload, request.signal);
    if (active()) accept(result);
  } catch (error) {
    if (!active()) return;
    if (error.status === 409) {
      try {
        const fresh = await post({action: "load"}, request.signal);
        if (active()) conflict(fresh);
        return;
      } catch {
        if (!active()) return;
      }
    }
    const message = error.validation || (error.status === 413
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
  const source = answer !== "Без опроса" ? answer :
    ({auto: "авто", excel: "Яндекс Диск"}[plan.source] || answer);
  const info = user.in_roster === false ? "Вне состава" :
    user.tasks.includes(task) ? source : "Нет в задаче · " + source;
  const months = ["янв.", "февр.", "мар.", "апр.", "мае", "июне", "июле", "авг.", "сент.", "окт.", "нояб.", "дек."];
  const count = user.load;
  const times = count % 10 >= 2 && count % 10 <= 4 && !(count % 100 >= 12 && count % 100 <= 14)
    ? "раза" : "раз";
  return "(" + info + ") · в " + months[Number(plan.month.slice(5)) - 1] + " — " + count + " " + times;
}

function edit(target, day, role, person) {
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
  let selectedKey;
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
    const groups = [
      el("fieldset"), el("fieldset"), el("fieldset"),
    ];
    const titles = ["Назначена задача «" + task + "»", "Остальные участники служения", "Вне состава"];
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
  search.addEventListener("input", filter);
  choices.addEventListener("change", event => {
    selectedKey = event.target.value;
    if (exchange) exchange.textContent = swapLabel;
    confirm.disabled = false;
  });
  filter();
  box.append(title, el("h2", add ? "Добавить участника" : nameOf(person)), field, choices, confirm);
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

function renderSheet(draft) {
  const sheet = byId("sheet");
  const dates = byId("dates");
  dates.replaceChildren();
  sheet.replaceChildren(el("h2", plan.service.name.toLocaleUpperCase("ru")));
  if (plan.status === "empty") {
    const text = el("div", "", "pad");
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
    const section = el("section");
    section.append(el("div", "вс " + date(day), "day"));
    dates.append(button(date(day), () => section.scrollIntoView({block: "start"})));
    for (const role of plan.tasks) {
      const task = role.name;
      const keys = assignments(plan.slots, day, task);
      const row = el("div", "", draft ? "slot" : "slot read");
      const label = el("div", task, "role " + (palette.get(role.color) || ""));
      const when = actual(day, task);
      if (when !== "вс " + date(day)) label.append(el("small", when));
      const fields = el("div");
      function slot(person) {
        const empty = person === undefined;
        const text = empty ? "Свободное место" : nameOf(person);
        const item = draft ? button("", () => edit(item, day, role, person), "person") : el("div", "", "person");
        const changed = plan.has_approved && !assignments(plan.approved, day, task).includes(person);
        item.append(el("span", text, empty ? "danger" : changed ? "change" : ""));
        if (draft) item.append(el("small", "⌄"));
        fields.append(item);
      }
      keys.forEach(slot);
      for (let i = keys.length; i < role.needed; i++) slot();
      if (!fields.childElementCount) slot();
      row.append(label, fields);
      if (draft) {
        const plus = button("+", () => edit(plus, day, role), "add");
        plus.setAttribute("aria-label", "Добавить · " + when + " · " + task);
        row.append(plus);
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
  sheet.append(note());
}

function prepare() {
  const url = plan.publish_url;
  if (typeof url === "string" && /^https:\/\/t\.me\/[A-Za-z0-9_]+\?start=[A-Za-z0-9_-]+$/.test(url)) {
    if (tg.openTelegramLink) tg.openTelegramLink(url);
    else location.assign(url);
  } else {
    dialog("Отправка графика", el("p", "Откройте «График → Отправить» в личном чате с ботом."),
      button("Закрыть", closeModal));
  }
}

function publicationButton() {
  return button("Подготовить отправку в Telegram", prepare, "primary");
}

function approve() {
  run({action: "approve", version: plan.version, operations, acknowledged_warnings: plan.warnings}, result => {
    install(result, [], "График утверждён. В чаты ничего не отправлено.");
    const buttons = actions(button("Не отправлять", closeModal));
    if (plan.publication?.telegram || plan.publication?.max) buttons.append(publicationButton());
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
  byId("service").textContent = "Служение · " + plan.service.name;
  const title = monthName();
  byId("month").textContent = title[0].toLocaleUpperCase("ru") + title.slice(1);
  byId("status").className = draft ? "tag" : "tag ok";
  byId("status").textContent = {draft: "Черновик", approved: "Утверждён", empty: "Нет графика"}[plan.status];
  byId("source").textContent = {auto: "Авто", excel: "Яндекс Диск", poll: "Опрос"}[plan.source] || "";
  byId("undo").disabled = !operations.length;
  byId("undo").hidden = !draft;
  byId("publication").replaceChildren(...publication().children);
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
    buttons.append(button("Создать черновик", () => run({action: "create", version: plan.version},
      result => install(result, [], "Черновик создан. Действующий график не изменился."))));
    if (plan.publication?.telegram || plan.publication?.max) buttons.append(publicationButton());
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

for (const [id, handler] of [["refresh", refresh], ["undo", undo], ["template", template]]) {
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

"use strict";

const tg = window.Telegram?.WebApp;
const query = new URLSearchParams(location.search);
const service = query.get("service"), month = query.get("month");
const $ = id => document.getElementById(id);
let members = [], selected, busy = false, changes = [], services = {}, enabled = [];
let scope = query.get("scope") === "all" ? "" : service;
const monthLabel = new Date(month + "-01T12:00:00Z").toLocaleDateString("ru-RU", {month:"long",year:"numeric"});
const make = (tag, text = "", cls = "") => {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = cls;
  return node;
};

async function api(action, params = {}, sid = action === "directory" ? service : selected.id) {
  const response = await fetch("team-api", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({init_data: tg.initData, service: sid, month, payload: {action, ...params}})
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Обновите карточку.");
  return result;
}

async function run(fn) {
  if (busy) return;
  busy = true;
  $("create").inert = $("card").inert = $("directory").inert = $("refresh").disabled = true;
  $("status").textContent = "Подождите…";
  try {
    $("status").textContent = await fn() || "";
  } catch (e) {
    $("status").textContent = e instanceof TypeError ? "Нет связи. Обновите данные перед повтором." : e.message;
  } finally {
    busy = false;
    $("create").inert = $("card").inert = $("directory").inert = $("refresh").disabled = false;
    window.scrollTo(0, 0);
  }
}

function showList() {
  $("add").hidden = scope ? !enabled.includes(scope) : !enabled.length;
  const list = $("list");
  list.replaceChildren();
  const term = $("search").value.toLowerCase().trim();
  for (const member of members) {
    const entries = member.entries.filter(row => !scope || scope === row.id);
    if (!entries.length || ![member.local_name, ...entries.flatMap(r => [r.local_name, r.short_name])]
        .some(value => value && value.toLowerCase().includes(term))) continue;
    const label = scope ? entries[0].short_name || entries[0].local_name : member.local_name;
    const button = make("button");
    const text = make("span", label);
    text.append(make("small", entries.map(r => services[r.id]).join(" · ")));
    button.append(text);
    button.onclick = () => run(() => openCard(entries[0]));
    list.append(button);
  }
  if (!list.childElementCount) list.append(make("p", "Участники не найдены"));
}

async function reload() {
  const result = await api("directory");
  services = result.services;
  enabled = result.enabled;
  $("create").hidden = true;
  $("scope").replaceChildren(new Option("Все мои служения", ""));
  for (const [id, name] of Object.entries(services)) $("scope").add(new Option(name, id));
  $("scope").value = scope;
  members = result.members;
  changes = [];
  $("card").hidden = true;
  $("directory").hidden = false;
  showList();
}

function control(parent, title, input) {
  const label = make("label", title);
  label.append(input);
  parent.append(label);
  return input;
}

function check(parent, title, checked, cls = "") {
  const label = make("label", title, "check " + cls);
  const input = make("input");
  input.type = "checkbox";
  input.checked = checked;
  label.prepend(input);
  parent.append(label);
  return input;
}

function dropdown(parent, title, value, options) {
  const select = make("select");
  for (const [v, caption] of options) select.add(new Option(caption, v));
  select.value = String(value ?? "");
  return control(parent, title, select);
}

function dates(row) {
  if (row.dates === null) return "Даты требуют уточнения";
  if (!row.days) return "Нет утверждённых назначений";
  return row.dates.map(day => day.slice(5).split("-").reverse().join(".")).join(" · ") +
    " (дней за месяц — " + row.days + ")";
}

function telegramControl(info, update) {
  const box = $("telegram");
  box.replaceChildren();
  if (!info) return;
  const username = info.can_bind && info.username;
  const status = !info.bound ? "Не привязан" : username ? "@" + username.replace(/^@/, "") : "Привязан";
  box.append(make("strong", "Telegram · " + status));
  if (!info.can_bind) {
    box.append(make("p", info.services?.length ? "Сначала уточните запись участника в составе." :
      "Для смены Telegram обратитесь к суперадминистратору."));
    return;
  }
  const unavailable = "Не удалось открыть бота. Нажмите «Обновить» и откройте карточку заново.";
  if (!info.link || !tg?.openTelegramLink) {
    box.append(make("p", unavailable));
    return;
  }
  const button = make("button", info.bound ? "🔄 Сменить аккаунт Telegram" : "➕ Привязать Telegram");
  button.type = "button";
  const hint = make("p");
  hint.setAttribute("role", "status");
  box.append(button, hint);
  button.onclick = () => {
    update();
    if (busy || button.disabled) return;
    try {
      tg.openTelegramLink(info.link);
      tg.close();
    } catch {
      hint.textContent = unavailable;
    }
  };
  return editing => {
    button.disabled = editing;
    hint.textContent = editing ? "Сначала сохраните или отмените правки в карточке." : "";
  };
}

function pairEditor(parent, row, update) {
  const box = make("div", "", "pair");
  parent.append(box);
  let partner = row.peers.find(p => p.membership_id === row.peer_id);
  const title = () => "🤝 Вместе" + (row.pair_hidden ? " · Связь с другим служением" :
    partner ? " · " + partner.local_name + " — " + partner.service_name : "");
  function button(label, action, cls = "") {
    const node = make("button", label, cls);
    node.type = "button";
    node.onclick = action;
    return node;
  }
  function show() {
    box.replaceChildren(make("strong", title()));
    if (row.pair_hidden) return;
    if (!row.can_pair || !row.revision) {
      box.append(make("p", "Сначала уточните запись участника в составе."));
      return;
    }
    const options = row.peers.filter(p => p !== partner);
    const actions = make("div", "", "row");
    if (options.length) {
      actions.append(button(partner ? "Изменить" : "＋ Добавить связь", () => edit(options)));
    } else box.append(make("p", "Нет свободных участников"));
    if (partner) actions.append(button("Снять связь", () => choose(null), "remove"));
    box.append(actions);
  }
  function choose(value) {
    partner = value;
    show();
    update();
  }
  function edit(options) {
    box.replaceChildren(make("strong", title()));
    const groups = new Map(options.map(p => [p.service_id, p.service_name]));
    const group = dropdown(box, "Служение", options[0].service_id, groups);
    const member = dropdown(box, "Участник", "", []);
    function populate() {
      member.replaceChildren();
      for (const p of options) {
        if (p.service_id === group.value) member.add(new Option(p.local_name, p.membership_id));
      }
    }
    group.onchange = populate;
    populate();
    const actions = make("div", "", "row");
    actions.append(button("Отмена", () => choose(partner)),
      button("Сохранить", () => choose(options.find(p => p.membership_id === +member.value))));
    box.append(actions);
    update();
  }
  show();
  return () => partner?.membership_id ?? null;
}

function dayLabel(offset) {
  if (offset === null) return "По задаче";
  if (offset === 0) return "Воскресенье";
  const weekday = ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"][(offset + 7) % 7];
  return weekday + " (Вс " + (offset > 0 ? "+" : "−") + Math.abs(offset) + ")";
}

function section(row, update) {
  const adding = row.membership_id === null;
  const block = make("details");
  block.open = adding || row.membership_id === selected.membership_id;
  block.append(make("summary", row.name));
  $("sections").append(block);
  if (!row.revision) {
    pairEditor(block, row, update);
    if (row.pair_hidden) block.append(make("p", "Сначала уточните запись участника в составе."));
    return () => null;
  }
  const fields = make("fieldset");
  block.append(fields);
  const alias = control(fields, "Имя в служении", make("input"));
  alias.value = row.short_name;
  alias.maxLength = 32;
  alias.placeholder = row.local_name;
  fields.append(make("h2", "Задачи"));
  const assigned = new Set(row.tasks.map(task => task.issue_id));
  const tasks = row.choices.map(task => [task.issue_id, check(fields, task.name, assigned.has(task.issue_id))]);
  const offsets = [["", "По задаче"], [0, "Воскресенье"]];
  for (let i = -6; i <= 6; i++) {
    if (i) offsets.push([i, dayLabel(i)]);
  }
  const day = dropdown(fields, "Свой день", row.day_offset, offsets);
  const peer = pairEditor(fields, row, update);
  const limits = make("div", "", "row");
  fields.append(make("h2", "Дней в месяц"), limits);
  const range = Array.from({length: 6}, (_, i) => [i, String(i)]);
  const low = dropdown(limits, "Минимум", row.month_min, [["", "По служению"], ...range]);
  const high = dropdown(limits, "Максимум", row.month_max, [["", "Без лимита"], ...range]);
  const exclude = check(block, adding ? "Отменить добавление" : "Исключить из служения", false, "exclude");
  exclude.disabled = !adding && !row.can_exclude;
  if (!adding && !row.can_exclude) block.append(make("p", row.draft_sundays === null
    ? (row.unverified_draft_owner
      ? "Не удалось проверить владельца назначения. Уточните привязку Telegram перед исключением."
      : "В черновике есть назначение тёзки. Уточните его перед исключением.")
    : "Для снятия связи «Вместе» нужны права в обоих служениях."));
  return () => {
    fields.disabled = exclude.checked;
    high.disabled = low.value === "";
    const patch = {};
    if (adding && exclude.checked) return null;
    if (exclude.checked) patch.exclude = true;
    else {
      if (peer() !== row.peer_id) patch.peer_id = peer();
      if (alias.value.trim() !== row.short_name) patch.short_name = alias.value.trim();
      if (day.value !== String(row.day_offset ?? "")) patch.day_offset = day.value === "" ? null : +day.value;
      const min = low.value === "" ? null : +low.value;
      const max = min === null || high.value === "" ? null : +high.value;
      if (min !== row.month_min || max !== row.month_max) patch.limit = min === null ? null : [min, max];
      if (tasks.some(([key, box]) => box.checked !== assigned.has(key))) {
        patch.issue_ids = tasks.filter(([, box]) => box.checked).map(([key]) => key);
      }
    }
    if (adding) return {add_service_id: row.service_id, revision: row.revision, fields: patch};
    return Object.keys(patch).length ? {membership_id: row.membership_id, revision: row.revision, fields: patch} : null;
  };
}

async function openCard(member) {
  selected = member;
  const card = await api("load", {membership_id: member.membership_id});
  $("name").textContent = member.local_name;
  const setTelegramEditing = telegramControl(card.telegram, update);
  $("global").replaceChildren();
  $("additions").replaceChildren();
  $("other").replaceChildren();
  if (card.other_services.length) {
    $("other").append(make("h2", "Другие служения"), make("small", monthLabel + " · Только просмотр"));
    for (const row of card.other_services) $("other").append(make("p", row.name + "\n" + dates(row)));
  }
  $("sections").replaceChildren();
  const collect = card.memberships.map(row => section(row, update));
  if (card.global_revision) {
    const name = control($("global"), "Общее имя", make("input"));
    name.value = card.global_name;
    name.maxLength = 80;
    collect.push(() => name.value.trim() === card.global_name ? null :
      {global_name: name.value.trim(), revision: card.global_revision});
  }
  for (const row of card.additions) {
    const add = make("button", "＋ Добавить · " + row.name);
    add.type = "button";
    add.onclick = () => {
      add.remove();
      collect.push(section(row, update));
      update();
    };
    $("additions").append(add);
  }
  function update() {
    changes = collect.map(read => read()).filter(Boolean);
    const choosingPair = !!$("sections").querySelector(".pair select:enabled");
    $("save").disabled = !changes.length || choosingPair;
    setTelegramEditing?.(!!changes.length || choosingPair);
  }
  $("card").oninput = update;
  $("card").onchange = update;
  $("card").onsubmit = event => {
    event.preventDefault();
    update();
    if ($("save").disabled || busy) return;
    const actions = [];
    for (const change of changes) {
      if ("global_name" in change) {
        actions.push("Общее имя — " + change.global_name);
        continue;
      }
      const row = change.add_service_id ? card.additions.find(r => r.service_id === change.add_service_id)
        : card.memberships.find(r => r.membership_id === change.membership_id);
      if (change.add_service_id) actions.push("Добавить · " + row.name);
      if (change.fields.exclude) {
        const sundays = row.draft_sundays.map(day => day.split("-").reverse().join("."));
        actions.push("Исключить · " + row.name + "\n" + monthLabel + " · " +
          dates({...row, days: row.dates?.length}) +
          (sundays.length ? "\nИз черновиков удалятся назначения за недели с воскресеньями " +
            sundays.join(", ") + "." : "") +
          (row.paired ? "\nСвязь «Вместе» будет снята." : ""));
      }
      const f = change.fields;
      if ("short_name" in f) actions.push(row.name + " · Имя в служении — " + (f.short_name || row.local_name));
      if ("day_offset" in f) actions.push(row.name + " · Свой день — " + dayLabel(f.day_offset));
      if ("limit" in f) actions.push(row.name + " · Дней в месяц — " + (f.limit
        ? "от " + f.limit[0] + (f.limit[1] === null ? ", без максимума" : " до " + f.limit[1]) : "по служению"));
      if ("issue_ids" in f) actions.push(row.name + " · Задачи — " +
        (row.choices.filter(t => f.issue_ids.includes(t.issue_id)).map(t => t.name).join(", ") || "не выбраны"));
      if ("peer_id" in change.fields) {
        const partner = row.peers.find(p => p.membership_id === change.fields.peer_id);
        actions.push(row.name + " · " + (partner ? "Вместе с " + partner.local_name + " · " + partner.service_name :
          "Снять связь «Вместе»"));
      }
    }
    if (!actions.length) return save();
    $("summary").textContent = member.local_name + "\n" + actions.join("\n") +
      "\nУтверждённые графики сохранятся. Изменятся только указанные параметры.";
    reviewAction(save, "Подтвердить", false, true);
  };
  update();
  $("directory").hidden = true;
  $("card").hidden = false;
}

function save() {
  return run(async () => {
    await api("save", {membership_id: selected.membership_id, changes});
    changes = [];
    $("card").hidden = true;
    try {
      await reload();
    } catch {
      throw new Error("Изменения сохранены. Не удалось загрузить список. Нажмите «Обновить».");
    }
  });
}

function reviewAction(commit, caption, namesake = false, editing = false) {
  $("namesake").hidden = !namesake;
  $("separate").checked = false;
  $("accept").textContent = caption;
  $("accept").className = editing ? "danger" : "";
  $("accept").disabled = namesake;
  $("separate").onchange = () => { $("accept").disabled = !$("separate").checked; };
  $("accept").onclick = () => {
    if (busy || (namesake && !$("separate").checked)) return;
    $("confirm").close();
    return commit();
  };
  $("confirm").showModal();
}

function choices(parent, labels, onSelect) {
  const box = make("div", "", "row choice");
  parent.append(box);
  const buttons = labels.map((text, index) => {
    const button = make("button", text);
    button.type = "button";
    button.onclick = () => {
      buttons.forEach((item, i) => item.setAttribute("aria-pressed", String(i === index)));
      onSelect(index);
    };
    box.append(button);
    return button;
  });
  buttons[0].onclick();
}

async function createFields() {
  const sid = $("target").value;
  const fields = $("create-fields");
  fields.replaceChildren();
  $("review").disabled = true;
  const options = await api("create_options", {}, sid);
  const normalized = value => Array.from(value, char => options.fold?.[char] ?? char.toLowerCase())
    .join("").replaceAll("ё", "е").replace(/[\s\u001c-\u001f\u0085]+/gu, " ").trim()
    .replaceAll("( ", "(").replaceAll(" )", ")");
  if (!options.tasks.length) {
    fields.append(make("p", "В служении нет активных задач."));
    return;
  }
  const tabs = make("div"), fresh = make("div"), fromTeam = make("div");
  fields.append(tabs, fresh, fromTeam);
  const name = control(fresh, "Имя и фамилия", make("input"));
  name.maxLength = 80;
  name.autocomplete = "off";
  name.placeholder = "Например, Ирина Тихонова";
  const hint = make("p");
  let bind, existing;
  choices(fresh, ["Привязать Telegram", "Позже"], index => {
    bind = index === 0;
    hint.textContent = bind
      ? "После записи в личном чате бота нажмите «Выбрать пользователя» и подтвердите аккаунт. Ссылка действует 10 минут только для вас."
      : "Участник будет записан без Telegram. Привязка доступна в его карточке.";
  });
  fresh.append(hint);
  const search = control(fromTeam, "Имя или служение", make("input"));
  search.type = "search";
  const member = dropdown(fromTeam, "Участник", "", []);
  search.oninput = () => {
    member.replaceChildren(new Option("Выберите участника", ""));
    for (const row of options.existing) {
      const label = [row.local_name, row.service_name, ...row.tasks].join(" · ");
      if (normalized(label).includes(normalized(search.value))) member.add(new Option(label, row.membership_id));
    }
  };
  search.oninput();
  if (!options.existing.length) fromTeam.replaceChildren(make("p", "Нет доступных карточек с подтверждённым Telegram."));
  choices(tabs, ["Записать нового", "Из служения"], index => {
    existing = index === 1;
    fresh.hidden = existing;
    fromTeam.hidden = !existing;
    $("review").disabled = existing && !options.existing.length;
  });
  const alias = control(fields, "Имя в служении", make("input"));
  alias.maxLength = 32;
  alias.placeholder = "Если отличается от полного имени";
  fields.append(make("h2", "Задачи в служении"));
  const tasks = options.tasks.map(task => {
    const input = check(fields, task, options.implicit);
    input.disabled = options.implicit;
    return [task, input];
  });
  const limit = dropdown(fields, "Лимит дней в месяц", "", [["", "По служению"],
    ...Array.from({length: 5}, (_, i) => [i + 1, String(i + 1)])]);
  const warning = make("p");
  warning.setAttribute("role", "alert");
  fields.append(warning);
  $("create").onsubmit = event => {
    event.preventDefault();
    if (busy || $("review").disabled || $("target").value !== sid) return;
    const source = existing && options.existing.find(row => row.membership_id === +member.value);
    const full = existing ? source?.local_name : name.value.trim();
    const local = alias.value.trim() || full;
    const selectedTasks = tasks.filter(([, box]) => box.checked).map(([task]) => task);
    warning.textContent = !full ? (existing ? "Выберите участника." : "Укажите имя участника.") :
      local.length > 32 ? "Укажите имя в служении длиной до 32 символов." :
      !selectedTasks.length ? "Выберите хотя бы одну задачу." : "";
    if (warning.textContent) return;
    const namesake = !existing && options.names.some(value => normalized(value) === normalized(full));
    const payload = existing ? {source_membership_id: source.membership_id, revision: source.revision} : {name: full, bind};
    if (namesake) payload.separate = true;
    if (alias.value.trim()) payload.short_name = alias.value.trim();
    if (limit.value) payload.month_max = +limit.value;
    payload.tasks = selectedTasks;
    if (options.issue_ids) payload.issue_ids = options.issue_ids.filter((id, i) => tasks[i][1].checked);
    $("summary").textContent = [full + (existing ? " · " + source.service_name : ""),
      services[sid] + " · " + local, selectedTasks.join(" · "),
      limit.value ? "Лимит дней в месяц — " + limit.value : "Лимит по служению",
      existing ? "Настройки в исходном служении сохранятся." : hint.textContent,
      namesake ? "В другом служении есть тёзка. Проверьте раздел «Из служения»." : ""].join("\n");
    reviewAction(() => run(() => createMember(sid, payload)), existing ? "Добавить" : "Создать", namesake);
  };
}

async function createMember(sid, payload) {
  const result = await api("create", payload, sid);
  $("create").hidden = true;
  if (payload.bind && result.telegram?.link && tg?.openTelegramLink) {
    try {
      tg.openTelegramLink(result.telegram.link);
      tg.close();
      return "Участник записан. Подтвердите аккаунт в личном чате бота.";
    } catch { /* The new entry is already saved. Offer the card for a retry. */ }
  }
  scope = sid;
  $("search").value = "";
  try {
    await reload();
  } catch {
    return "Участник записан. Нажмите «Обновить», чтобы открыть список.";
  }
  return payload.bind ? "Участник записан без Telegram. Повторите привязку в его карточке."
    : result.local_name + " теперь в команде.";
}

$("stay").onclick = () => $("confirm").close();
$("add").onclick = () => run(async () => {
  const target = $("target");
  target.replaceChildren();
  for (const [id, name] of Object.entries(services)) if (enabled.includes(id)) target.add(new Option(name, id));
  if (enabled.includes(scope || service)) target.value = scope || service;
  await createFields();
  $("directory").hidden = true;
  $("create").hidden = false;
});
$("target").onchange = () => run(createFields);
$("create-back").onclick = $("create-cancel").onclick = () => {
  $("create").hidden = true;
  $("directory").hidden = false;
};
$("scope").onchange = () => { scope = $("scope").value; showList(); };
$("search").oninput = showList;
$("back").onclick = $("cancel").onclick = $("refresh").onclick = () => {
  if (($("create").hidden && !changes.length) || window.confirm("Выйти без сохранения правок?")) run(reload);
};
if (query.get("from") === "editor") {
  $("to-editor").hidden = false;
  $("to-editor").onclick = () => {
    location.href = "editor?" + new URLSearchParams({service, month, team: "1"});
  };
}
if (tg?.initData) {
  tg.ready();
  run(reload);
} else $("status").textContent = "Откройте страницу из Telegram.";

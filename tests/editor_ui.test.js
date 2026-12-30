"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(join(__dirname, "../bot/report_assets/editor.js"), "utf8")
  .replace(/refresh\(\);\s*$/, "");

function node(tag) {
  const classes = new Set();
  return {
    tag, children: [], textContent: "", className: "", value: "", isConnected: true,
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    get childElementCount() { return this.children.length; },
    get childNodes() { return this.children; },
    addEventListener(event, callback) { this["on" + event] = callback; },
    setAttribute(key, value) { this[key] = value; },
    querySelector(selector) {
      return selector === ":checked" ? descendants(this).find(item => item.checked) : null;
    },
    classList: {add: name => classes.add(name), contains: name => classes.has(name), remove: name => classes.delete(name)},
    close() { this.open = false; },
    showModal() { this.open = true; },
    focus() { this.focused = true; },
    scrollIntoView() { this.scrolled = true; },
  };
}

const text = item => typeof item === "string" ? item : item.textContent + item.children.map(text).join("");
const descendants = item => typeof item === "string" ? [] : [item, ...item.children.flatMap(descendants)];
const find = (root, tag, label = "") => descendants(root).find(item => item.tag === tag && text(item).includes(label));
const click = (root, label) => {
  const control = find(root, "button", label);
  assert.ok(control && !control.disabled, label);
  control.onclick();
};

function editor({miniApp = true} = {}) {
  const calls = [], ids = {};
  const get = id => ids[id] ??= node(id);
  const tg = {
    initData: "auth_date=" + Math.floor(Date.now() / 1000),
    ready() {}, expand() {}, openTelegramLink(url) { calls.push(url); }, close() { calls.push("closed"); },
  };
  const doc = {
    ...node("document"), getElementById: get, createElement: node, createElementNS: (_, tag) => node(tag),
    querySelector: selector => selector === "script[data-mini-app]" && !miniApp ? null : get(selector),
    querySelectorAll: () => [],
  };
  const day = "2027-01-03", actual = "2027-01-02";
  const record = {
    service: {name: "Кухня"}, month: "2027-01", status: "draft", source: "poll", warnings: [], errors: [],
    people: [
      {key: "a", name: "Анна", in_roster: true, tasks: ["Старший", "В смене"], load: 1},
      {key: "b", name: "Вера", in_roster: true, tasks: ["В смене"], load: 1, membership_id: 23},
      {key: "c", name: "Глеб", in_roster: true, tasks: ["Старший"], load: 0},
    ],
    tasks: [{name: "Старший", needed: 1, max: 1}, {name: "В смене", needed: 2, max: 3}],
    dates: [day], slots: {[day]: {"Старший": ["a"], "В смене": ["a", "b"]}},
    slot_dates: {[day]: {"Старший": {a: actual}, "В смене": {a: actual, b: day}}},
    previous_dates: {a: ["2026-12-26", "2026-12-19"]}, current_dates: {a: [actual, actual], b: [day]},
    links: Object.fromEntries(["repl", "texts", "view", "send"].map(key =>
      [key, "https://t.me/fixture_bot?start=" + key])),
  };
  const context = {
    window: {...node("window"), Telegram: {WebApp: tg}}, document: doc,
    URLSearchParams, location: {search: "?service=kitchen&month=2027-01&team=1"},
    sessionStorage: {setItem(key, value) { calls.push({key, value}); }, removeItem() {}},
    matchMedia: () => node("mobile"), setTimeout() {}, clearTimeout() {},
    Option: function(label, value) { return {...node("option"), textContent: label, value}; },
    record, calls,
  };
  vm.createContext(context);
  const evaluate = source => vm.runInContext(source, context);
  evaluate(script);
  evaluate(`plan = record; people = new Map(record.people.map(person => [person.key, person]));
    run = (payload, accept, endpoint = "editor-api") => {
      calls.push({payload, endpoint});
      if (payload.action === "history") accept({items: [{title: payload.before ? "Создание" : "Утверждение",
        time: "09:00", details: ["<текст>"]}], next: payload.before ? 0 : 7});
    };`);
  return {get, evaluate, record, calls, modal: get("modal"), tg};
}

test("workload counts actual dates once, includes people without assignments and locates both tasks", () => {
  const {evaluate, get, modal, calls} = editor();
  evaluate("renderSheet(true); workload()");
  const sheet = get("sheet");
  assert.match(text(sheet), /2 из 3 · минимум 2/);
  assert.match(text(sheet), /По необход\./);
  assert.match(text(sheet), /Ранее: 19\.12, 26\.12В янв: 02\.01/);
  assert.match(text(modal), /Анна1 день/);
  assert.match(text(modal), /26\.12–02\.01 · 1 нед\./);
  assert.match(text(modal), /Глеб0 дней/);
  const sort = find(modal, "select");
  sort.value = "asc";
  sort.onchange();
  assert.ok(text(modal).indexOf("Глеб") < text(modal).indexOf("Анна"));
  click(modal, "02.01");
  assert.equal(modal.open, false);
  const marked = descendants(sheet).filter(item => item.classList.contains("located"));
  assert.equal(marked.length, 2);
  assert.ok(marked[0].focused && marked[0].scrolled);
  assert.deepEqual(calls, []);
});

test("vacancies, full shifts and missing prior history are distinct", () => {
  const {evaluate, record, get} = editor();
  record.previous_dates = null;
  const shift = record.slots[record.dates[0]]["В смене"];
  shift.pop();
  evaluate("renderSheet(true)");
  assert.match(text(get("sheet")), /1 из 3 · минимум 2/);
  assert.match(text(get("sheet")), /Свободно/);
  assert.match(text(get("sheet")), /Ранее: Нет данных/);
  shift.push("b", "c");
  evaluate("renderSheet(false)");
  assert.match(text(get("sheet")), /3 из 3 · минимум 2/);
  assert.doesNotMatch(text(get("sheet")), /По необход\.|Свободно/);
  const buttons = descendants(get("sheet")).filter(item => item.tag === "button");
  assert.deepEqual(buttons.map(item => item.className), ["date-toggle"]);
});

test("numbered positions show people before all free seats and keep one add control per task", () => {
  const {evaluate, record, get} = editor();
  const day = record.dates[0];
  record.slots[day]["В смене"] = [null, "b", null];
  record.tasks[1].max = 4;
  evaluate("render()");
  const sheet = get("sheet");
  assert.equal(get("source").textContent, "Создан через опрос");
  assert.match(text(sheet), /Не хватает · 1/);
  const labels = descendants(sheet).map(item => item["aria-label"]).filter(Boolean);
  assert.deepEqual(labels.filter(label => label.startsWith("вс 03.01 · В смене")), [
    "вс 03.01 · В смене · 1 · Вера", "вс 03.01 · В смене · 2 · Свободно",
    "вс 03.01 · В смене · 3 · По необход.", "вс 03.01 · В смене · 4 · По необход.",
  ]);
  assert.equal(labels.filter(label => label.startsWith("Добавить участника")).length, 2);
  assert.deepEqual(record.slots[day]["В смене"], [null, "b", null]);
  record.source = "excel";
  record.tasks[0].enabled = false;
  evaluate("render()");
  assert.equal(get("source").textContent, "Создан из файла");
  assert.equal(descendants(sheet).filter(item => item.className === "add").length, 1);
  record.status = "empty";
  evaluate("render()");
  assert.ok(get("source").hidden);
});

test("draft picker separates qualifications, preserves search and warns before an exceptional assignment", () => {
  const {evaluate, record, get, calls, modal} = editor();
  record.people.push({key: "d", name: "Ева", in_roster: false, tasks: [], load: 0});
  evaluate(`run = (payload, accept) => accept({...plan, warnings: ["Нет допуска"]}); renderSheet(true)`);
  click(get("sheet"), "Анна");
  const dock = get("dock");
  assert.deepEqual(descendants(dock).filter(item => item.tag === "legend").map(text),
    ["Старший", "Не «Старший»", "Вне состава"]);
  assert.equal(find(find(dock, "label", "Ева"), "input").disabled, true);
  const search = find(dock, "input");
  search.value = "Вер";
  search.oninput();
  assert.doesNotMatch(text(dock), /Глеб|Ева/);
  const choice = find(find(dock, "label", "Вера"), "input");
  choice.checked = true;
  descendants(dock).find(item => item.className === "choices").onchange({target: choice});
  click(dock, "Заменить");
  assert.match(text(modal), /Нет допуска.*Разовое назначение/);
  assert.equal(evaluate("operations.length"), 0);
  click(modal, "параметрах команды");
  assert.deepEqual(calls, [{key: "editor:teamMember", value: JSON.stringify({service:"kitchen",month:"2027-01",membership_id:23})}]);
  assert.equal(evaluate("location.href"), "team?service=kitchen&month=2027-01&from=editor");
});

test("team navigation preserves pending draft changes and never writes an unfinished selection", () => {
  const {evaluate, calls, modal} = editor();
  evaluate("operations = [{op:'remove'}]; openTeam(record.people[1])");
  assert.match(text(modal), /Сохраните изменения/);
  assert.equal(evaluate("location.href"), undefined);
  assert.deepEqual(calls, []);
  assert.equal(evaluate("operations.length"), 1);
});

test("poll entry loads settings once with the version and signal of the initial schedule", async () => {
  const {evaluate, calls} = editor();
  await evaluate(`initialPanel = "poll";
    record.version = "v1";
    run = (payload, accept) => { pendingLoad = accept(record, "signal"); };
    post = async (payload, signal) => { calls.push([payload.action, payload.version, signal]); return {poll: true}; };
    pollPreferences = result => calls.push(result.poll);
    let pendingLoad;
    refresh();
    pendingLoad;`);
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [["settings","v1","signal"],true]);
  await evaluate("refresh(); pendingLoad");
  assert.equal(calls.length, 2);
});

test("open poll and empty schedule link to formation for the same service and month, guarding edits", () => {
  const {evaluate, record, modal, get} = editor();
  Object.assign(record, {version:"v1", status:"empty", poll_open:true, poll_answered:0, poll_total:4,
    poll_deadline:"02.01 20:00"});
  evaluate("render()");
  const status = get("poll-status");
  assert.equal(status.hidden, false);
  assert.match(text(status), /Опрос идёт до 02\.01 20:00 МСКОтветили 0 из 4/);
  const url = "app?service=kitchen&month=2027-01&page=form";
  click(status, "Перейти к опросу");
  assert.equal(evaluate("location.href"), url);
  evaluate("location.href = ''");
  click(get("sheet"), "Сформировать график");
  assert.equal(evaluate("location.href"), url);
  evaluate("location.href = ''; operations = [{op:'add'}]; settings()");
  click(modal, "Сформировать график");
  assert.match(text(modal), /Сохраните изменения/);
  assert.equal(evaluate("location.href"), "");
  record.poll_open = false;
  evaluate("render()");
  assert.ok(status.hidden);
  assert.equal(text(status), "");
});

test("standalone editor ignores stale team=1, shows poll progress and keeps its own settings", () => {
  const {evaluate, record, modal, get, calls} = editor({miniApp: false});
  Object.assign(record, {version:"v1", status:"empty", poll_open:true, poll_answered:2, poll_total:4,
    poll_deadline:"02.01 20:00"});
  evaluate("render()");
  const status = get("poll-status");
  assert.equal(status.hidden, false);
  assert.match(text(status), /Опрос идёт до 02\.01 20:00 МСКОтветили 2 из 4/);
  assert.equal(find(status, "button"), undefined);
  assert.match(text(get("sheet")), /в личном чате с ботом/);
  assert.equal(find(get("sheet"), "button"), undefined);
  evaluate("settings()");
  assert.doesNotMatch(text(modal), /Сформировать график|Команда/);
  click(modal, "Тексты");
  assert.equal(calls.at(-1).endpoint, "editor-api");
  assert.equal(calls.at(-1).payload.action, "settings");
  record.status = "draft";
  evaluate("closeModal(); render()");
  click(get("sheet"), "Анна");
  assert.doesNotMatch(text(get("dock")), /Добавить в служение/);
  assert.match(text(get("dock")), /Снять с задачи/);
});

test("an open poll requires a separate stop or keep decision, while a closed poll sends neither", () => {
  for (const stop of [true, false, undefined]) {
    const {evaluate, record, calls, modal} = editor();
    Object.assign(record, {version:"v1", poll_open:stop !== undefined, warnings:["Не хватает людей"]});
    evaluate("review()");
    if (stop !== undefined) {
      assert.match(text(modal), /На следующем шаге выберите/);
      click(modal, "Принять и продолжить");
      assert.match(text(modal), /Остановить опрос\?/);
      click(modal, "Назад к проверке");
      assert.equal(calls.length, 0);
      click(modal, "Принять и продолжить");
      click(modal, stop ? "Утвердить и остановить" : "Утвердить и оставить");
    } else {
      click(modal, "К утверждению");
      assert.equal(calls.length, 0);
      click(modal, "×");
      assert.match(text(modal), /Проверка/);
      assert.equal(calls.length, 0);
      click(modal, "К утверждению");
      click(modal, "Принять предупреждения и утвердить");
    }
    assert.equal(calls.length, 1);
    assert.deepEqual(JSON.parse(JSON.stringify(calls[0].payload)), {
      action:"approve", version:"v1", operations:[], acknowledged_warnings:["Не хватает людей"],
      ...(stop === undefined ? {} : {stop_poll:stop}),
    });
  }
});

test("a failed Telegram stop never asks the administrator to approve a saved plan twice", () => {
  const {evaluate, modal} = editor();
  evaluate(`plan.poll_open = true;
    run = (payload, accept) => accept({...record, status:"approved", poll_open:false, poll_stop_failed:true});
    approve(true)`);
  assert.match(text(modal), /График утверждён.*не смог остановить опрос в Telegram/);
  assert.doesNotMatch(text(modal), /Опрос остановлен/);
  assert.equal(find(modal, "button", "Утвердить"), undefined);
});

test("draft swaps exclude duplicates and can narrow cross-task choices to the same task on another day", () => {
  const {evaluate, record, calls, modal} = editor();
  const [day] = record.dates;
  record.slots[day]["В смене"] = ["b"];
  record.dates.push("2027-01-10");
  record.slots["2027-01-10"] = {"В смене": ["a", "c"], "Старший": ["c"]};
  evaluate(`run = async (payload, accept) => {
    calls.push(payload.operations.at(-1)); accept(record);
  }; swap(record.dates[0], "Старший", "a")`);
  const select = find(modal, "select");
  const filter = find(modal, "input");
  assert.match(text(modal), /Только эта задача в другие дни/);
  assert.deepEqual(select.children.map(text), ["вс 03.01 · В смене · Вера", "вс 10.01 · Старший · Глеб"]);
  assert.equal(calls[0].op, "swap_tasks");
  assert.ok(calls[0].confirm_cross_task);
  filter.checked = true;
  filter.onchange();
  assert.deepEqual(select.children.map(text), ["вс 10.01 · Старший · Глеб"]);
  assert.equal(calls.at(-1).op, "swap");
  assert.equal(calls.at(-1).other_day, "2027-01-10");
  assert.equal(evaluate("operations.length"), 0);
  click(modal, "Подтвердить обмен");
  assert.equal(evaluate("operations[0].other_person"), "c");
});

test("empty exchange filter invalidates the previous preview and keeps the selected candidate", () => {
  const {evaluate, record, calls, modal} = editor();
  record.slots[record.dates[0]]["В смене"] = ["b", "c"];
  evaluate(`run = async (payload, accept) => {
    calls.push(payload.operations.at(-1)); accept(record);
  }; swap(record.dates[0], "Старший", "a", "b")`);
  const filter = find(modal, "input");
  filter.checked = true;
  filter.onchange();
  assert.match(text(modal), /Снимите отметку/);
  assert.ok(find(modal, "button", "Подтвердить обмен").disabled);
  assert.equal(calls.length, 1);
  filter.checked = false;
  filter.onchange();
  assert.deepEqual(calls.map(item => item.other_person), ["b", "b"]);
  assert.ok(!find(modal, "button", "Подтвердить обмен").disabled);
});

test("settings only open valid bot links and require confirmation with pending changes", () => {
  const {evaluate, modal, calls, record} = editor();
  evaluate("operations = [{op:'remove'}]; settings()");
  assert.equal(descendants(modal).find(item => item.className === "settings-grid").children.length, 7);
  assert.doesNotMatch(text(modal), /Формирование/);
  click(modal, "Замены");
  assert.deepEqual(calls, []);
  click(modal, "К графику");
  assert.equal(evaluate("operations.length"), 1);
  evaluate("settings()");
  click(modal, "Вид");
  click(modal, "Уйти без сохранения");
  assert.deepEqual(calls, [record.links.view, "closed"]);
  record.links = {texts: "https://t.me.evil.invalid/test?start=x"};
  record.status = "empty";
  evaluate("settings()");
  assert.ok(find(modal, "button", "Картинка").disabled);
  assert.doesNotMatch(text(modal), /Тексты|Публикация|Замены/);
});

test("history paginates saved events without changing editor state", () => {
  const {evaluate, modal, calls} = editor();
  evaluate("operations = [{op:'add'}]; journal()");
  click(modal, "Показать ещё");
  assert.match(text(modal), /Утверждение.*Автор неизвестен.*Создание/);
  assert.match(text(modal), /Источник · Опрос/);
  assert.deepEqual(calls.map(call => call.payload.before), [0, 7]);
  assert.ok(find(modal, "button", "Показать ещё").hidden);
  assert.equal(evaluate("operations.length"), 1);
});

test("a new namesake needs explicit confirmation and a separate team request", () => {
  const {evaluate, modal, calls} = editor();
  evaluate(`memberForm({tasks:['Старший'], names:['Алёна Тестова']}, '2027-01-03','Старший','a')`);
  descendants(modal).find(item => item.type === "text").value = "Алена  Тестова";
  click(modal, "Позже");
  const confirm = find(modal, "button", "Записать");
  assert.ok(confirm.disabled);
  const box = find(modal, "input");
  box.checked = true;
  box.onchange();
  click(modal, "Записать");
  assert.equal(calls[0].endpoint, "team-api");
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].payload)),
    {action: "create", name: "Алена  Тестова", tasks: ["Старший"], bind: false, separate: true});
});

test("existing membership uses its server revision without sending a name or Telegram account", () => {
  const {evaluate, modal, calls} = editor();
  evaluate(`memberForm({tasks:['Старший'], existing:[{membership_id:4, local_name:'Ева',
    revision:'rev', tasks:['Камера'],service_name:'Слайды'}]},'2027-01-03','Старший','a')`);
  click(modal, "Из служения");
  click(modal, "Ева");
  click(modal, "Проверить");
  click(modal, "Добавить");
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].payload)),
    {action: "create", tasks: ["Старший"], source_membership_id: 4, revision: "rev"});
});

test("opening member creation with pending changes needs a separate save decision", () => {
  const {evaluate, modal, calls} = editor();
  evaluate("operations = [{op:'remove'}]; addMember('2027-01-03', 'В смене', 'a')");
  click(modal, "Назад");
  assert.deepEqual(calls, []);
  assert.equal(evaluate("operations.length"), 1);
  evaluate("addMember('2027-01-03', 'В смене', 'a')");
  click(modal, "Сохранить и продолжить");
  assert.equal(calls[0].endpoint, "editor-api");
  assert.equal(calls[0].payload.action, "save");
  assert.equal(calls[0].payload.operations[0].op, "remove");
});

test("indistinguishable member sources keep the chosen row through confirmation without exposing IDs", () => {
  const {evaluate, modal, calls} = editor();
  evaluate(`memberForm({tasks:['Старший'], existing:[3711, 4812].map(membership_id => ({
    membership_id, local_name:'Ева', revision:'rev', tasks:['Камера'], service_name:'Слайды'
  }))},'2027-01-03','Старший','a')`);
  click(modal, "Из служения");
  assert.doesNotMatch(text(modal), /3711|4812/);
  click(modal, "Ева · №2");
  click(modal, "Проверить");
  assert.match(text(modal), /Ева · №2/);
  click(modal, "Добавить");
  assert.equal(calls[0].payload.source_membership_id, 4812);
});

test("binding uses only a valid server link and provides a fallback after the member has been saved", async () => {
  const {evaluate, modal, calls, tg} = editor();
  const saved = "({membership_id:5,local_name:'Ева',telegram:{link:'https://t.me/fixture_bot?start=bind_test'}})";
  await evaluate("memberCreated(" + saved + ",true)");
  assert.deepEqual(calls, ["https://t.me/fixture_bot?start=bind_test", "closed"]);
  tg.openTelegramLink = () => { throw new Error("offline"); };
  await evaluate("memberCreated(" + saved + ",true)");
  assert.match(text(modal), /Участник записан.*повторить в «Команде»/);
  assert.equal(evaluate("openBot('https://example.com/?start=bind_test')"), false);
  assert.equal(calls.length, 2);
});

test("server case folding applies to the editor confirmation", () => {
  const {evaluate, modal} = editor();
  evaluate("memberForm({tasks:['Старший'], names:['Anna Gross'], fold:{'ß':'ss'}}, '2027-01-03','Старший','a')");
  descendants(modal).find(item => item.type === "text").value = "Anna Groß";
  click(modal, "Позже");
  assert.ok(find(modal, "button", "Записать").disabled);
});

test("date hints toggle only one day and reset on schedule changes without requests", () => {
  const {evaluate, get, record, calls} = editor();
  record.dates.push("2027-01-10");
  record.slots["2027-01-10"] = {"Старший": ["a"]};
  const before = JSON.stringify(record);
  const sheet = get("sheet");
  const controls = () => descendants(sheet).filter(node => node.className === "date-toggle");
  const hidden = () => descendants(sheet).filter(node => node.className === "hints").map(node => node.hidden);
  evaluate("renderSheet(true)");
  assert.deepEqual(hidden(), [true, true, true, true]);
  assert.match(controls()[0]["aria-label"], /03\.01/);
  controls()[0].onclick();
  assert.equal(controls()[0]["aria-pressed"], "true");
  assert.deepEqual(hidden(), [false, false, false, true]);
  evaluate("renderSheet(true)");
  assert.deepEqual(hidden(), [false, false, false, true]);
  controls()[0].onclick();
  assert.equal(controls()[0]["aria-pressed"], "false");
  assert.deepEqual(hidden(), [true, true, true, true]);
  assert.equal(JSON.stringify(record), before);
  controls()[1].onclick();
  evaluate('plan.status = "approved"; renderSheet(false)');
  assert.deepEqual(hidden(), [true, true, true, true]);
  controls()[1].onclick();
  assert.deepEqual(hidden(), [true, true, true, false]);
  evaluate('plan.month = "2027-02"; renderSheet(false)');
  assert.deepEqual(hidden(), [true, true, true, true]);
  assert.deepEqual(calls, []);
});

test("approval highlights dates and names without changing warning text", () => {
  const {evaluate, record, modal} = editor();
  const warning = "⚠️ 03.01 · Скатерти. Анна Белова не входит в смену. Связь желательная.";
  record.warnings = [warning, "2027-01-03 · Смена: у «Тест <1>» нет допуска к задаче."];
  evaluate("review()");
  assert.equal(text(find(modal, "strong")), "⚠️ 03.01 · Скатерти. Анна Белова");
  assert.ok(text(modal).includes(warning));
  assert.equal(text(find(modal, "strong", "Тест")), "2027-01-03 · Смена: у «Тест <1>»");
});

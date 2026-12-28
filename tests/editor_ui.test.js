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
    tag, children: [], textContent: "", className: "", value: "",
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    get childElementCount() { return this.children.length; },
    get childNodes() { return this.children; },
    addEventListener(event, callback) { this["on" + event] = callback; },
    setAttribute(key, value) { this[key] = value; },
    classList: {add: name => classes.add(name), contains: name => classes.has(name)},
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

function editor() {
  const calls = [], ids = {};
  const get = id => ids[id] ??= node(id);
  const tg = {
    initData: "auth_date=" + Math.floor(Date.now() / 1000),
    ready() {}, expand() {}, openTelegramLink(url) { calls.push(url); }, close() { calls.push("closed"); },
  };
  const doc = {
    ...node("document"), getElementById: get, createElement: node, createElementNS: (_, tag) => node(tag),
    querySelector: get, querySelectorAll: () => [],
  };
  const day = "2027-01-03", actual = "2027-01-02";
  const record = {
    service: {name: "Кухня"}, month: "2027-01", status: "draft", source: "poll",
    people: [{key: "a", name: "Анна"}, {key: "b", name: "Вера"}, {key: "c", name: "Глеб"}],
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
  assert.equal(find(get("sheet"), "button"), undefined);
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

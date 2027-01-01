"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(join(__dirname, "../bot/report_assets/editor.js"), "utf8")
  .replace(/refresh\(\);\s*$/, "");

function node(tag) {
  return {
    tag, children: [], textContent: "", value: "",
    get childNodes() { return this.children; },
    get lastElementChild() { return this.children.at(-1); },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    addEventListener(name, fn) { this["on" + name] = fn; },
    setAttribute(name, value) { this[name] = value; },
    showModal() { this.open = true; }, close() { this.open = false; },
    focus() {}, scrollIntoView() {},
  };
}
const text = item => typeof item === "string" ? item : item.textContent + item.children.map(text).join("");
const all = item => typeof item === "string" ? [] : [item, ...item.children.flatMap(all)];
const find = (item, tag, title = "") => all(item).find(x => x.tag === tag && text(x).includes(title));
const press = (item, title) => {
  const b = find(item, "button", title);
  assert.ok(b && !b.disabled, title);
  b.onclick();
};

function setup(mini = true) {
  const ids = {}, calls = [];
  const get = id => ids[id] ??= node(id);
  const data = {
    version: "v1", running: true, has_chat: true, window_options: true,
    view: {format: "text", show_changes: true, update: "edit", switch: "replace"},
    texts: [{kind: "q", title: "Вопрос", value: "Свой текст", default: "Встроенный", fields: ["month"], limit: 30}],
    poll: {
      enabled: false, start_time: "09:15", deadline_time: "21:45", duration_days: 3, remind_days: 2,
      format: "tasks", reverse_poll: false, day_from: 0, day_to: 0, month_min: 0, month_max: null,
      allocation_priority: 1, people: [{key: "x", name: "Ольга", day: 0}, {key: "y", name: "Ольга", day: null}],
    },
  };
  const ctx = vm.createContext({
    window: {...node("window"), Telegram: {WebApp: {initData: "auth_date=" + Math.floor(Date.now() / 1000),
      ready() {}, expand() {}}}},
    document: {...node("document"), getElementById: get, querySelector: selector => !mini && selector === "script[data-mini-app]" ? null : get(selector),
      createElement: node, createElementNS: (_, tag) => node(tag)},
    location: {search: "?service=kitchen&month=2027-01&team=1"}, URLSearchParams, data,
    matchMedia: () => node("mobile"), setTimeout() {}, clearTimeout() {},
    Option: function(label, value) { return {...node("option"), textContent: label, value}; },
    capture(payload) { calls.push(JSON.parse(JSON.stringify(payload))); },
  });
  const evaluate = source => vm.runInContext(source, ctx);
  evaluate(script);
  evaluate(`
    plan = {service: {name: "Кухня"}, version: data.version, status: "draft"};
    operations = [{op: "remove"}];
    run = (payload, accept) => {
      capture(payload);
      if (payload.action === "settings") accept(data);
      else if (payload.action.endsWith("_preview")) accept({preview: "<пример>"});
      else accept({...data, version: "v2", view: payload.view || data.view});
    };
    post = async payload => { capture(payload); return {version: "v2"}; };
    install = (next, pending) => {plan = next; operations = pending;};
    settings();
  `);
  return {modal: get("modal"), calls, evaluate};
}

test("view preview and save preserve pending schedule edits and advance version", () => {
  const {modal, calls, evaluate} = setup();
  press(modal, "Вид");
  assert.deepEqual(calls.shift(), {action: "settings", version: "v1"});
  const format = find(modal, "select");
  format.value = "png";
  modal.children[2].onchange();
  press(modal, "Пример");
  assert.match(text(modal), /<пример>/);
  press(modal, "Сохранить");
  assert.deepEqual(calls.map(c => c.action), ["view_preview", "view_save"]);
  assert.deepEqual(calls[1].view, {format: "png", show_changes: true, update: "edit", switch: "replace"});
  assert.equal(evaluate("plan.version"), "v2");
  assert.equal(evaluate("operations.length"), 1);
});

test("text form retains changes on cancelled close and explicitly clears a custom text", () => {
  const {modal, calls} = setup();
  press(modal, "Тексты");
  press(modal, "Вопрос");
  const input = find(modal, "textarea");
  input.value = "Мой вопрос";
  input.oninput();
  modal.children[2].oninput();
  press(modal, "Назад");
  modal.oncancel({preventDefault() {}});
  assert.equal(find(modal, "textarea").value, "Мой вопрос");
  press(modal, "Предпросмотр");
  assert.deepEqual(calls.at(-1), {action: "text_preview", version: "v1", kind: "q", value: "Мой вопрос"});
  press(modal, "Вернуть встроенный");
  assert.doesNotMatch(text(modal), /<пример>/);
  press(modal, "Сохранить");
  assert.deepEqual(calls.at(-1), {action: "text_save", version: "v1", kind: "q", value: null});
});

test("failed preview after poll save retries pending operations at the committed version", async () => {
  const {modal, calls, evaluate} = setup();
  press(modal, "Сроки, дни и нагрузка");
  const body = find(modal, "div", "Запуск и напоминания");
  find(find(body, "label", "Минимум"), "select").value = "1";
  body.onchange();
  evaluate(`
    const savedRun = run;
    let saving;
    run = (payload, accept) => savedRun(payload, result => {saving = accept(result);});
    post = async () => {throw Error("offline");};
  `);
  press(modal, "Сохранить");
  await assert.rejects(evaluate("saving"), /offline/);
  assert.equal(evaluate("plan.version"), "v2");
  press(modal, "Обновить график");
  assert.deepEqual(calls.at(-1), {action: "preview", version: "v2", operations: [{op: "remove"}]});
  assert.equal(evaluate("operations.length"), 1);
});

test("poll sections keep controls when toggled, clamp reminders, validate limits and replay unsaved edits", async () => {
  const {modal, calls, evaluate} = setup();
  press(modal, "Сроки, дни и нагрузка");
  const groups = all(modal).filter(x => x.tag === "details");
  assert.equal(groups.length, 4);
  for (const section of groups) {
    assert.equal(section.children[0].tag, "summary");
    section.open = true;
  }
  const body = find(modal, "div", "Запуск и напоминания");
  const select = title => find(find(body, "label", title), "select");
  const duration = select("Срок ответа");
  duration.value = "1";
  duration.onchange();
  assert.equal(select("Напомнить").value, "0");
  select("Минимум").value = "3";
  select("Максимум").value = "2";
  body.onchange();
  assert.ok(find(modal, "button", "Сохранить").disabled);
  select("Максимум").value = "null";
  select("Начало периода").value = "-1";
  const personal = all(groups[3]).filter(x => x.tag === "select");
  personal[1].value = "-3";
  body.onchange();
  assert.ok(find(body, "label", "Варианты ответа").hidden);
  press(modal, "Сохранить");
  await Promise.resolve();
  assert.equal(calls[1].action, "poll_save");
  assert.equal(calls[1].poll.start_time, "09:15");
  assert.equal(calls[1].poll.month_max, null);
  assert.deepEqual(calls[1].poll.people, [{key: "x", day: 0}, {key: "y", day: -3}]);
  assert.deepEqual(calls[2], {action: "preview", version: "v2", operations: [{op: "remove"}]});
  assert.equal(evaluate("operations.length"), 1);
});

function replacements() {
  const ui = setup();
  ui.evaluate(`
    plan.has_approved = true;
    const slot = {day:"2027-01-02",task:"Скатерти",name:"Ольга",key:"slot-1", candidates:[
      {key:"candidate-2",name:"Вера",load:1,busy:false,at_limit:false,dates:["2027-01-09"]}]};
    const options = [null,"2027-01-09"].flatMap(swap_date => [false,true].map(duty_changed => ({
      swap_date,duty_changed,token:(swap_date || "single") + "-" + duty_changed,
      warnings: duty_changed ? ["Есть расхождение"] : [],together:duty_changed,
      changes:[{day:slot.day,task:slot.task,new_name:"Вера",old_name:"Ольга"},
        ...(swap_date ? [{day:swap_date,task:slot.task,new_name:"Ольга",old_name:"Вера"}] : []),
        ...(duty_changed ? [{day:slot.day,task:"Смена",new_name:"Вера",old_name:"Ольга"}] : [])],
    })));
    run = (payload, accept) => {
      capture(payload);
      if (payload.action === "replacement_options") accept({version: "v1",slots:[slot]});
      if (payload.action === "replacement_preview") accept({version: "v1",options});
      if (payload.action === "replacement_commit") accept({saved:true});
    };
    settings();
  `);
  return ui;
}

test("active replacements never silently discard pending draft operations", () => {
  const {modal, calls, evaluate} = replacements();
  press(modal, "Замены");
  assert.match(text(modal), /Сохранить правки в черновике/);
  press(modal, "К графику");
  assert.equal(evaluate("operations.length"), 1);
  assert.deepEqual(calls, []);
});

test("approved replacement uses actual date, explicit swap and linked server option", () => {
  const {modal, calls, evaluate} = replacements();
  evaluate("operations = []");
  press(modal, "Замены");
  assert.match(text(modal), /02\.01/);
  press(modal, "Ольга");
  press(modal, "Вера");
  assert.deepEqual(calls.at(-1), {action:"replacement_preview",version:"v1",slot:"slot-1",candidate:"candidate-2"});
  assert.match(text(modal), /Вера — вместо: Ольга/);
  const mode = find(modal, "select");
  mode.value = "2027-01-09";
  mode.onchange();
  const linked = find(find(modal, "label", "Связанные назначения"), "select");
  linked.value = "1";
  linked.onchange();
  assert.match(text(modal), /09\.01 · СкатертиОльга — вместо: Вера/);
  assert.match(text(modal), /02\.01 · СменаВера — вместо: Ольга/);
  assert.equal(calls.length, 2);
  press(modal, "Назначить с расхождением");
  assert.deepEqual(calls[2], {action:"replacement_commit",version:"v1",token:"2027-01-09-true"});
  assert.deepEqual(calls[3], {action:"load"});
});

test("a server-blocked replacement cannot be committed", () => {
  const {modal, calls, evaluate} = replacements();
  evaluate("operations = [];options[0].error='Нет допуска';options[0].token=null");
  press(modal, "Замены");
  press(modal, "Ольга");
  press(modal, "Вера");
  assert.match(text(modal), /Нет допуска/);
  assert.ok(find(modal, "button", "Подтвердить замену").disabled);
  assert.equal(calls.length, 2);
});

test("direct approved exchange keeps only the chosen other day and its server-confirmed options", () => {
  const {modal, calls, evaluate} = replacements();
  evaluate("operations = []; slot.candidates[0].dates.unshift(slot.day)");
  press(modal, "Замены");
  press(modal, "Ольга");
  press(modal, "Обмен датами");
  assert.deepEqual(all(modal).filter(item => item.tag === "h3").map(text), ["09.01"]);
  press(modal, "Вера");
  assert.doesNotMatch(text(modal), /Только замена/);
  assert.match(text(modal), /Обмен датами · 02.01 и 09.01/);
  press(modal, "Подтвердить обмен");
  assert.deepEqual(calls[2], {action:"replacement_commit",version:"v1",token:"2027-01-09-false"});
});

test("publication previews both channels and sends only the confirmed approved month", () => {
  const {modal, calls, evaluate} = setup();
  evaluate(`
    plan.has_approved = true;
    plan.publication = {telegram: "Ещё не отправляли", max: "Ещё не отправляли"};
    settings();
  `);
  press(modal, "Публикация");
  assert.match(text(modal), /несохранённые правки/);
  assert.deepEqual(calls, []);
  evaluate(`
    operations = [];
    run = (payload, accept) => {
      capture(payload);
      if (payload.action === "publication_preview")
        accept({telegram: "Текст TG", max: "Текст MAX", confirmation: "one-time"});
      else accept({channels: {telegram: "Действующая версия", max: "В очереди"}, pin_failed: true, unsent_notice: "Новая смена"});
    };
    settings();
  `);
  press(modal, "Публикация");
  find(modal, "textarea").value = "Разово";
  press(modal, "Предпросмотр");
  assert.match(text(modal), /Текст TG/);
  assert.doesNotMatch(text(modal), /Текст MAX/);
  press(modal, "MAX");
  assert.match(text(modal), /Текст MAX/);
  assert.doesNotMatch(text(modal), /Текст TG/);
  assert.deepEqual(calls, [{action:"publication_preview", version:"v1", extra:"Разово"}]);
  press(modal, "Подтвердить отправку");
  assert.deepEqual(calls[1], {action:"publication_send", version:"v1", extra:"Разово", confirmation:"one-time"});
  assert.match(text(modal), /Telegram · Действующая версия.*MAX · В очереди.*закрепить.*Новая смена/);
});

test("explicit discard returns to the previous menu without discarding schedule changes", () => {
  const {modal, calls, evaluate} = setup();
  press(modal, "Тексты");
  press(modal, "Вопрос");
  const input = find(modal, "textarea");
  input.value = "Другой текст";
  input.oninput();
  modal.children[2].oninput();
  modal.oncancel({preventDefault() {}});
  press(modal, "Отменить правки");
  assert.equal(modal.open, true);
  assert.match(text(modal), /Тексты служения/);
  assert.equal(evaluate("operations.length"), 1);
  assert.deepEqual(calls.map(c => c.action), ["settings"]);
});

test("publication return preserves note and position and requires a fresh confirmation", () => {
  const {modal, calls, evaluate} = setup();
  evaluate(`
    operations = [];
    plan.has_approved = true;
    plan.publication_format = "text";
    plan.publication = {telegram: "Ещё не отправляли"};
    let serial = 0;
    run = (payload, accept) => {
      capture(payload);
      if (payload.action === "publication_preview")
        accept({telegram:"План", confirmation:"preview-" + ++serial});
      else accept({channels:{telegram:"Отправлено"}});
    };
    settings();
  `);
  press(modal, "Публикация");
  find(modal, "textarea").value = "  Встреча в 9  ";
  find(modal, "select").value = "after";
  press(modal, "Предпросмотр");
  press(modal, "×");
  assert.equal(find(modal, "textarea").value, "  Встреча в 9  ");
  assert.equal(find(modal, "select").value, "after");
  press(modal, "×");
  modal.oncancel({preventDefault() {}});
  press(modal, "Назад");
  press(modal, "Сохранить и выйти");
  assert.match(text(modal), /Информация и параметры/);
  press(modal, "Публикация");
  assert.equal(find(modal, "select").value, "after");
  press(modal, "Предпросмотр");
  assert.deepEqual(calls.map(c => c.action), ["publication_preview", "publication_preview"]);
  press(modal, "Подтвердить отправку");
  assert.deepEqual(calls[2], {action:"publication_send", version:"v1", extra:"  Встреча в 9  ",
    extra_after:true, confirmation:"preview-2"});
  evaluate("settings()");
  press(modal, "Публикация");
  assert.equal(find(modal, "textarea").value, "");
});

test("unsaved settings can be resumed from the previous menu without a write", () => {
  const {modal, calls} = setup();
  press(modal, "Тексты");
  press(modal, "Вопрос");
  const input = find(modal, "textarea");
  input.value = "Черновой вопрос";
  input.oninput();
  press(modal, "×");
  press(modal, "Оставить в форме");
  assert.match(text(modal), /Тексты служения/);
  press(modal, "Вопрос");
  assert.equal(find(modal, "textarea").value, "Черновой вопрос");
  assert.deepEqual(calls.map(c => c.action), ["settings"]);
});

test("date-only changes suppress the unchanged message in standalone and Mini App reviews", () => {
  for (const mini of [false, true]) {
    const {evaluate} = setup(mini);
    evaluate(`Object.assign(plan, {has_approved:true, dates:["2027-01-03"], changes:[],
      tasks:[{name:"Смена", skip_dates:["2027-01-03"], approved_skip_dates:[]}]})`);
    const log = () => text(evaluate("reviewAssignments()[1]"));
    assert.match(log(), /Смена — Нет/);
    assert.doesNotMatch(log(), /без изменений/);
    evaluate("plan.tasks[0].approved_skip_dates = plan.dates");
    assert.match(log(), /без изменений/);
    evaluate("plan.tasks[0].skip_dates = []");
    assert.match(log(), /Нужен ответственный/);
    assert.doesNotMatch(log(), /без изменений/);
  }
});

test("common text retains only actual edits on back", () => {
  const {modal, evaluate} = setup();
  evaluate('plan.template = "Исходный"');
  for (const [value, changed] of [["Исходный", false], ["Новый", true], ["Исходный", false]]) {
    evaluate("template()");
    find(modal, "textarea").value = value;
    press(modal, "Назад");
    assert.equal(evaluate('formDrafts.has("common")'), changed);
  }
});

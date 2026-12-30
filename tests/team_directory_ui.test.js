"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(join(__dirname, "../bot/report_assets/team.js"), "utf8");
const plain = node => [node.textContent, ...node.children.map(plain)].join(" ");
const target = {service: "sound", membership_id: 17, month: "2027-01"};

async function directory(stored) {
  const calls = [], ids = {};
  const element = tag => ({
    addEventListener(event, fn) { this["on" + event] = fn; },
    showModal() { this.open = true; }, close() { this.open = false; },
    tag, children: [], value: "",
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    add(item) { this.append(item); },
    setAttribute(key, value) { this[key] = value; },
    querySelector() { return null; }
  });
  const get = id => ids[id] ??= element(id);
  const entry = {id: "sound", local_name: "Анна", tasks: ["Смена"], schedule: "approved",
    dates: ["2027-01-03", "2027-01-10"], previous: "2026-12-27", day_offset: null,
    month_min: 0, month_max: 3, individual: true};
  const members = [true, false, null].map((notifications, index) => ({
    local_name: "Анна", username: index === 1 ? "anna_test" : "",
    entries: [{...entry, membership_id: 16 + index, notifications, partner: index === 1 ? "Вера — Звук" : null}]
  }));
  const storage = new Map([["editor:teamMember", JSON.stringify(stored)]]);
  const context = {
    window: {Telegram: {WebApp: {}}, scrollTo() {}, sessionStorage: {
      getItem: key => storage.get(key), removeItem: key => storage.delete(key)
    }},
    URLSearchParams, location: {search: "?service=sound&month=2027-01&from=editor"},
    Option: class {constructor(text, value) {this.textContent = text; this.value = String(value);}},
    document: {createElement: element, getElementById: get, querySelector() { return null; }},
    fetch: async (_, request) => {
      const {payload} = JSON.parse(request.body);
      calls.push(payload);
      return {ok: true, json: async () => payload.action === "directory"
        ? {members, services: {sound: "Звук"}, enabled: ["sound"]}
        : {memberships: [], other_services: [], additions: []}};
    }
  };
  vm.runInNewContext(script, context);
  await context.startTeam();
  assert.equal(storage.size, 0);
  return {calls, get, distinguish: context.distinguish};
}

test("numbered choices reserve literal service captions", async () => {
  const {distinguish} = await directory(null);
  assert.deepEqual([...distinguish(["Кухня", "Кухня", "кухня  · №1"])],
    ["Кухня · №2", "Кухня · №3", "кухня  · №1"]);
});

test("summary switch, Telegram search and namesakes keep the selected membership", async () => {
  const {get, calls} = await directory(null);
  const text = () => plain(get("list"));
  const captions = get("list").children.map(plain);
  assert.equal(new Set(captions).size, 3);
  assert.match(captions[0], /Анна · №1/);
  assert.match(captions[1], /Анна · @anna_test/);
  assert.match(captions[2], /Анна · №2/);
  assert.doesNotMatch(text(), /\b(16|17|18)\b/);
  assert.match(text(), /Смена/);
  assert.match(text(), /Вместе · Вера — Звук/);
  assert.doesNotMatch(text(), /Личные уведомления/);
  get("detailed").onclick();
  assert.equal(get("detailed")["aria-pressed"], "true");
  for (const value of ["03.01 · 10.01", "27.12.2026", "Включены", "Выключены", "Нет привязки Telegram"]) {
    assert.ok(text().includes(value), value);
  }
  get("search").value = "@ANNA";
  get("search").oninput();
  assert.equal(get("list").children.length, 1);
  assert.match(text(), /Анна · @anna_test/);
  assert.match(text(), /Выключены/);
  assert.doesNotMatch(text(), /Включены/);
  get("brief").onclick();
  assert.equal(get("brief")["aria-pressed"], "true");
  assert.doesNotMatch(text(), /Личные уведомления/);
  await get("list").children[0].onclick();
  assert.deepEqual(calls.at(-1), {action: "load", membership_id: 17});
});

test("editor handoff is one-use and scoped to the current directory and month", async () => {
  const {get, calls} = await directory(target);
  assert.equal(get("card").hidden, false);
  assert.deepEqual(calls.at(-1), {action: "load", membership_id: 17});
  for (const changed of [{month: "2027-02"}, {service: "kitchen"}, {membership_id: 99}, {membership_id: "17"}]) {
    const page = await directory({...target, ...changed});
    assert.deepEqual(page.calls, [{action: "directory"}]);
    assert.equal(page.get("directory").hidden, false);
  }
});

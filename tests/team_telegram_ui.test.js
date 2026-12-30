"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(join(__dirname, "../bot/report_assets/team.js"), "utf8");

function page() {
  const calls = [], ids = {};
  const element = tag => ({
    addEventListener(event, fn) { this["on" + event] = fn; },
    showModal() { this.open = true; }, close() { this.open = false; },
    tag, children: [],
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    setAttribute(key, value) { this[key] = value; },
    querySelector(selector) { return selector === ".pair select:enabled" && this.pairOpen; }
  });
  const get = id => ids[id] ??= element(id);
  const tg = {
    openTelegramLink(url) { calls.push(url); },
    close() { calls.push("closed"); }
  };
  const card = {memberships: [], other_services: [], additions: [], global_name: "Анна", global_revision: "v1"};
  const context = {
    window: {Telegram: {WebApp: tg}}, URLSearchParams, location: {search: "?month=2027-01"},
    document: {createElement: element, getElementById: get, querySelector() { return null; }},
    fetch: async (_, request) => {
      assert.equal(JSON.parse(request.body).payload.action, "load");
      return {ok: true, json: async () => card};
    }
  };
  vm.runInNewContext(script, context);
  return {
    calls, get, tg,
    async open(telegram) {
      card.telegram = telegram;
      await context.openCard({local_name: card.global_name, membership_id: 1, id: "sound"});
      return get("telegram").children;
    }
  };
}

const info = {bound: true, can_bind: true, username: "anna_example", link: "https://t.me/fixture_bot?start=bind_test"};

test("Telegram status and private handoff use the card's server-provided link", async () => {
  const {open, calls} = page();
  const [status, button] = await open(info);
  assert.equal(status.textContent, "@anna_example");
  assert.equal(button.type, "button");
  assert.equal(button.textContent, "Сменить");
  assert.equal(button["aria-label"], "Сменить Telegram");
  assert.deepEqual(calls, []);
  button.onclick();
  assert.deepEqual(calls, [info.link, "closed"]);
  assert.equal((await open({...info, username: ""}))[0].textContent, "Telegram привязан");
  const [unbound, bind] = await open({...info, username: "", bound: false});
  assert.equal(unbound.textContent, "Telegram не привязан");
  assert.equal(bind.textContent, "Привязать");
});

test("restricted and ambiguous cards remove the previous username and actions", async () => {
  const {open} = page();
  await open(info);
  const restricted = await open({...info, can_bind: false, services: []});
  assert.deepEqual(restricted.map(node => node.textContent),
    ["Telegram привязан", "Для смены Telegram обратитесь к суперадминистратору."]);
  const ambiguous = await open({...info, can_bind: false, services: ["Звук"]});
  assert.equal(ambiguous[1].textContent, "Сначала уточните запись участника в составе.");
  assert.ok(!ambiguous.some(node => node.tag === "button"));
  assert.deepEqual(await open(undefined), []);
});

test("an unsaved field or pending pair selection keeps the card open", async () => {
  const {get, open, calls} = page();
  const [, button, hint] = await open(info);
  const name = get("global").children[0].children[0];
  name.value = "Аня";
  get("card").oninput();
  assert.ok(button.disabled);
  assert.match(hint.textContent, /сохраните или отмените/);
  button.onclick();
  assert.equal(name.value, "Аня");
  name.value = "Анна";
  get("sections").pairOpen = true;
  get("card").onchange();
  assert.ok(button.disabled);
  button.onclick();
  assert.deepEqual(calls, []);
  get("sections").pairOpen = false;
  get("card").onchange();
  assert.equal(button.disabled, false);
  assert.equal(hint.textContent, "");
  button.onclick();
  assert.deepEqual(calls, [info.link, "closed"]);
});

test("a missing or failed Telegram handoff leaves the card accessible", async () => {
  const {open, tg, calls} = page();
  const unavailable = await open({...info, link: null});
  assert.ok(!unavailable.some(node => node.tag === "button"));
  assert.match(unavailable[1].textContent, /Обновить/);
  tg.openTelegramLink = () => { throw new Error("offline"); };
  const [, button, hint] = await open(info);
  button.onclick();
  assert.deepEqual(calls, []);
  assert.match(hint.textContent, /Обновить/);
});

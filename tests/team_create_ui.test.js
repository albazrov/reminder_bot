"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(join(__dirname, "../bot/report_assets/team.js"), "utf8");

function page(result) {
  const calls = [], ids = {};
  const element = tag => ({
    addEventListener(event, fn) { this["on" + event] = fn; },
    tag, children: [], value: "", hidden: false,
    append(...items) { this.children.push(...items); },
    prepend(...items) { this.children.unshift(...items); },
    replaceChildren(...items) { this.children = items; },
    add(item) { if (!this.children.length) this.value = item.value; this.append(item); },
    setAttribute(key, value) { this[key] = value; },
    showModal() { this.open = true; },
    close() { this.open = false; }
  });
  const get = id => ids[id] ??= element(id);
  const tg = {
    openTelegramLink(url) { calls.push(url); },
    close() { calls.push("closed"); }
  };
  const existing = [{membership_id: 17, local_name: "Фёдор", service_name: "Звук", tasks: ["A"], revision: "v1"}];
  const context = {
    window: {Telegram: {WebApp: tg}, scrollTo() {}}, URLSearchParams,
    location: {search: "?service=kitchen&month=2027-01"},
    Option: class {constructor(text, value) {this.textContent = text; this.value = String(value);}},
    document: {createElement: element, getElementById: get, querySelector() { return null; }},
    fetch: async (url, request) => {
      assert.equal(url, "team-api");
      const {payload, service} = JSON.parse(request.body);
      assert.equal(service, "kitchen");
      const responses = {
        directory: {enabled: ["kitchen"], services: {kitchen: "Кухня"}, members: []},
        create_options: {tasks: ["A"], issue_ids: [47], implicit: true, existing, names: ["Фёдор", "Anna Gross"], fold: {"ß": "ss"}},
        create: result
      };
      if (payload.action === "create") calls.push(payload);
      return {ok: true, json: async () => responses[payload.action]};
    }
  };
  vm.runInNewContext(script, context);
  const nodes = node => [node, ...(node.children || []).flatMap(nodes)];
  const find = label => nodes(get("create-fields")).find(n => n.textContent === label);
  return {
    calls, get, find,
    async open() {
      await context.reload();
      await get("add").onclick();
    },
    submit() { get("create").onsubmit({preventDefault() {}}); }
  };
}

test("unbound namesake requires explicit confirmation, then opens only the private server link", async () => {
  const link = "https://t.me/fixture_bot?start=bind_test";
  const {open, calls, get, find, submit} = page({telegram: {link}});
  await open();
  find("Имя и фамилия").children[0].value = "Федор";
  submit();
  assert.ok(get("confirm").open && get("accept").disabled);
  await get("accept").onclick();
  assert.deepEqual(calls, []);
  get("separate").checked = true;
  get("separate").onchange();
  await get("accept").onclick();
  assert.deepEqual(calls, [{action:"create", name:"Федор", tasks:["A"], issue_ids:[47], bind:true, separate:true}, link, "closed"]);
});

test("deferred binding and existing membership never open Telegram", async () => {
  const {open, calls, get, find, submit} = page({local_name:"Ира", telegram:{}});
  await open();
  find("Имя и фамилия").children[0].value = "Ира";
  find("Позже").onclick();
  find("Лимит дней в месяц").children[0].value = "2";
  submit();
  await get("accept").onclick();
  assert.deepEqual(calls, [{action:"create", name:"Ира", tasks:["A"], issue_ids:[47], bind:false, month_max:2}]);
  assert.ok(get("create").hidden && !get("directory").hidden);
  await get("add").onclick();
  find("Из служения").onclick();
  find("Участник").children[0].value = "17";
  submit();
  await get("accept").onclick();
  assert.deepEqual(calls[1], {action:"create", tasks:["A"], issue_ids:[47], source_membership_id:17, revision:"v1"});
});

test("no bot link still returns to the saved team instead of resubmitting the form", async () => {
  const {open, calls, get, find, submit} = page({local_name:"Ира", telegram:{}});
  await open();
  find("Имя и фамилия").children[0].value = "Ира";
  submit();
  await get("accept").onclick();
  assert.equal(calls.length, 1);
  assert.match(get("status").textContent, /записан без Telegram/);
  assert.ok(get("create").hidden && !get("directory").hidden);
});

test("server case folding applies to the team confirmation", async () => {
  const {open, get, find, submit} = page({});
  await open();
  find("Имя и фамилия").children[0].value = "Anna Groß";
  submit();
  assert.ok(get("confirm").open && get("accept").disabled);
});

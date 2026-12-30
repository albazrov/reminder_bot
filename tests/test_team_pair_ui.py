"""Exercise the team card in Node without sending requests to Telegram."""

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Для проверки JavaScript нужен Node.js")
class TeamPairUiTest(unittest.TestCase):
    def test_pair_controls_stage_changes_and_explain_unavailable_actions(self):
        script = Path(__file__).resolve().parents[1] / "bot/report_assets/team.js"
        harness = r"""
const assert = require("node:assert/strict");
const window = {}, location = {search: "?month=2027-01"};
class Option {
  constructor(text, value) { this.textContent = text; this.value = String(value); }
}
const element = tag => ({
  tag, children: [], addEventListener() {},
  append(...items) { this.children.push(...items); },
  prepend(...items) { this.children.unshift(...items); },
  replaceChildren(...items) { this.children = items; },
  add(item) { if (!this.children.length) this.value = item.value; this.append(item); }
});
const ids = {};
const document = {createElement: element, getElementById: id => ids[id] ??= element(id)};
"""
        scenarios = r"""
const peers = [
  {service_id: "sound", service_name: "Звук", local_name: "Вера", membership_id: 21},
  {service_id: "kitchen", service_name: "Кухня", local_name: "Наташа", membership_id: 23},
  {service_id: "kitchen", service_name: "Кухня", local_name: "Мария", membership_id: 24}
];
const row = {membership_id: 10, revision: "v1", can_pair: true, can_exclude: true, peers,
  short_name: "", tasks: [], choices: [], month_min: null, month_max: null, peer_id: null};
selected = row;
const descendants = node => [node, ...(node.children || []).flatMap(descendants)];
const nodes = () => descendants($("sections"));
const click = text => {
  const button = nodes().find(item => item.tag === "button" && item.textContent === text);
  assert.equal(button.type, "button");
  button.onclick();
};
const text = () => nodes().map(item => item.textContent).join(" ");
const render = fields => {
  $("sections").replaceChildren();
  return section({...row, ...fields}, () => {});
};
let read = render({});
assert.ok(text().indexOf("🤝 Вместе") < text().indexOf("Минимум"));
click("＋ Добавить связь");
const [group, member] = descendants(nodes().find(n => n.className === "pair")).filter(n => n.tag === "select");
assert.deepEqual(group.children.map(n => n.textContent), ["Звук", "Кухня"]);
assert.equal(member.value, "");
const accept = () => nodes().find(item => item.tag === "button" && item.textContent === "Сохранить");
assert.ok(accept().disabled);
member.value = "21";
member.onchange();
assert.ok(!accept().disabled);
group.value = "kitchen";
group.onchange();
assert.deepEqual(member.children.map(n => n.textContent), ["Выберите участника", "Наташа", "Мария"]);
assert.ok(accept().disabled);
member.value = "23";
member.onchange();
assert.equal(read(), null);
click("Сохранить");
assert.match(text(), /🤝 Вместе · Наташа — Кухня/);
assert.deepEqual(read().fields, {peer_id: 23});
click("Изменить");
click("Отмена");
assert.deepEqual(read().fields, {peer_id: 23});
click("Изменить");
const selection = descendants(nodes().find(n => n.className === "pair")).filter(n => n.tag === "select")[1];
selection.value = "21";
selection.onchange();
click("Сохранить");
assert.deepEqual(read().fields, {peer_id: 21});
click("Снять связь");
assert.equal(read(), null);
read = render({peer_id: 23, peers: [peers[1]]});
assert.match(text(), /Нет свободных участников/);
click("Снять связь");
assert.deepEqual(read().fields, {peer_id: null});
for (const [fields, message] of [
  [{peers: []}, "Нет свободных участников"],
  [{can_pair: false, revision: null}, "Сначала уточните запись участника в составе"],
  [{can_pair: false, pair_hidden: true}, "🤝 Вместе · Связь с другим служением"]
]) {
  read = render(fields);
  assert.ok(text().includes(message));
  assert.ok(!text().includes("Наташа"));
  assert.ok(!nodes().some(n => n.tag === "button"));
  assert.equal(read(), null);
}
"""
        subprocess.run(["node"], input=harness + script.read_text(encoding="utf-8") + scenarios,
                       text=True, check=True)

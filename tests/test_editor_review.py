"""Exercise the actual review renderer without connecting to Telegram."""

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Для проверки JavaScript нужен Node.js")
class EditorReviewTest(unittest.TestCase):
    def test_editor_ui(self):
        subprocess.run(["node", "--test", str(Path(__file__).with_name("editor_ui.test.js"))], check=True)

    def test_initial_plan_and_changes_to_approved_plan(self):
        editor = Path(__file__).resolve().parents[1] / "bot/report_assets/editor.js"
        script = editor.read_text(encoding="utf-8").removesuffix("refresh();\n")
        harness = r"""
const assert = require("node:assert/strict");
const window = {addEventListener() {}}, location = {search: ""};
const matchMedia = () => window;
const element = () => ({
  textContent: "", addEventListener() {},
  append(...children) { this.children = (this.children || []).concat(children); },
});
const document = {...window, createElement: tag => ({...element(), tag}), getElementById: element, querySelector: element};
"""
        scenarios = r"""
const day = "2027-01-03", task = "старший";
people = new Map([["a", {name: "Ания"}], ["b", {name: "Инна"}], ["c", {name: "Мария"}]]);
plan = {has_approved: false, dates: [day], tasks: [{name: task}, {name: "пироги"}],
  slots: {[day]: {[task]: ["b", "c"]}}, days: {[day]: {"пироги": "02.01–04.01"}},
  person_periods: {[day]: {[task]: {b: "03.01", c: "31.12"}}},
  changes: [{day, task, before: [], after: ["a"]}]};
const text = node => typeof node === "string" ? node :
  node.textContent + (node.children || []).map(text).join("");
const rows = () => {
  const groups = reviewAssignments()[1].children;
  assert.equal(groups.length, 1);
  assert.equal(groups[0].children[0].tag, "b");
  assert.equal(text(groups[0].children[0]), "3 января");
  return groups[0].children.slice(1);
};
assert.deepEqual(rows().map(text), ["03.01 · старший — Инна", "31.12 · старший — Мария",
  "02.01–04.01 · пироги — Свободное место"]);
plan.has_approved = true;
plan.approved_person_periods = {[day]: {[task]: {a: "03.01", c: "31.12"}}};
plan.changes = [{day, task, before: ["a", "c"], after: ["b", "c"]}];
assert.deepEqual(rows().map(text), ["03.01 · старший — Инна - вместо: Ания"]);
assert.equal(rows()[0].children[0].tag, "strong");
assert.equal(text(rows()[0].children[0]), "Инна");
plan.changes = [{day, task, before: [], after: ["b"]}, {day, task, before: ["a"], after: []}];
assert.deepEqual(rows().map(text), ["03.01 · старший — Добавлено: Инна", "03.01 · старший — Снято: Ания"]);
plan.changes = [{day, task, before: ["c"], after: [], after_period: "03.01"}];
assert.deepEqual(rows().map(text), ["31.12 · старший — Снято: Мария"]);
plan.changes = [{day, task, before: ["a", "c"], after: ["b"]}];
assert.deepEqual(rows().map(text), ["03.01 · старший — Добавлено: Инна (03.01). Снято: Ания (03.01), Мария (31.12)"]);
plan.person_periods[day][task].c = "01.01";
plan.changes = [{day, task, before: ["c"], after: ["c"]}];
assert.deepEqual(rows().map(text), ["01.01 · старший — Мария · вместо 31.12"]);
plan.person_periods[day][task] = {a: "30.12", c: "30.12"};
plan.approved_person_periods[day][task] = {a: "30.12", c: "30.12"};
plan.changes = [{day, task, before: ["a", "c"], after: ["c", "a"]}];
assert.deepEqual(rows().map(text), ["30.12 · старший — Новый порядок: Мария, Ания"]);
plan.approved_person_periods[day][task].a = "29.12";
assert.deepEqual(rows().map(text), ["30.12 · старший — Ания · вместо 29.12",
  "30.12 · старший — Новый порядок: Мария, Ания"]);
plan.changes[0].after = ["a", "c"];
assert.deepEqual(rows().map(text), ["30.12 · старший — Ания · вместо 29.12"]);
plan.person_periods[day][task].b = "03.01";
plan.changes[0].after = ["b", "c", "a"];
assert.deepEqual(rows().map(text), ["03.01 · старший — Добавлено: Инна",
  "30.12 · старший — Ания · вместо 29.12",
  "03.01 · старший — Новый порядок: Инна (03.01), Мария (30.12), Ания (30.12)"]);
plan.changes[0].after = ["b", "a", "c"];
assert.deepEqual(rows().map(text), ["03.01 · старший — Добавлено: Инна",
  "30.12 · старший — Ания · вместо 29.12"]);
"""
        subprocess.run(["node"], input=harness + script + scenarios, text=True, check=True)

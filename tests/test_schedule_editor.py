import asyncio
import json
import logging
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bot import readiness, schedule_plan
from bot.readiness import option_key
from bot.schedule_editor import EditorConflict, execute
from bot.service_registry import MaxSchedulePublication, ServiceRegistry, StaleDraftRefresh
from bot.services import task_day_key

MONTH = "2027-01"
ONE, TWO = "2027-01-03", "2027-01-10"
ROLE, OTHER = "звук", "сборка"
ADMIN = 1001


class ScheduleEditorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.r = ServiceRegistry(Path(temp.name) / "registry.sqlite3")
        self.r.initialize(ADMIN, -10001)
        self.r.set_group_chat(ADMIN, "sound", -10002, enabled=True)
        for i, name in enumerate("ABCD", 111):
            self.r.bind_service_member(ADMIN, "sound", name, i, tasks=[ROLE, OTHER] if name != "D" else [OTHER])
        self.slots = {ONE: {ROLE: ["A"], OTHER: ["D"]}, TWO: {ROLE: ["B"], OTHER: ["D"]}}
        self.draft()

    def draft(self, *, run_id=None, days=None, tasks=None):
        self.r.save_schedule_draft(
            "sound", MONTH, run_id=run_id, dates=list(self.slots), tasks=tasks or schedule_plan.plan_tasks(self.r, "sound"),
            slots=self.slots, last_served={}, days=days,
        )

    def stored(self):
        return self.r.get_schedule_plan("sound", MONTH)

    def call(self, action="load", state=None, *, actor=ADMIN, **args):
        return execute(self.r, actor, "sound", MONTH, {
            "action": action, "version": state["version"] if state else None, **args,
        })

    def publish(self):
        return self.r.approve_schedule_plan(
            ADMIN, "sound", MONTH, self.slots, chat_id=-10002, message_id=12, message_ids=[12, 13],
        )

    @staticmethod
    def replace(name="C"):
        return {"op": "replace", "day": ONE, "task": ROLE, "person": "A", "new_person": name}

    def test_approved_view_does_not_replace_the_draft(self):
        self.publish()
        self.slots[ONE][ROLE] = ["C"]
        self.draft()
        draft = self.call()
        self.assertEqual(draft["status"], "draft")
        approved = self.call(state=draft, approved_view=True)
        self.assertTrue(approved["read_only"])
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["slots"][ONE][ROLE], ["A"])
        self.assertEqual(self.call(), draft)
        with self.assertRaises(EditorConflict):
            self.call(state={"version": "old"}, approved_view=True)

    def test_dates_png_and_history_are_private_read_only_views(self):
        from bot import identity_catalog, identity_sync
        with self.r._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            identity_catalog.create_catalog(db)
            identity_catalog.backfill_catalog(db)
            identity_sync.prepare(db)
        state = self.call()
        self.assertIsNone(state["previous_dates"])
        self.assertEqual(state["current_dates"]["D"], [ONE, TWO])
        self.assertEqual(state["slot_dates"][ONE][ROLE]["A"], ONE)
        self.assertTrue(all(person.get("membership_id") for person in state["people"]))
        before = len(self.call("history")["items"])
        self.r.save_schedule_draft("sound", MONTH, run_id=None, dates=list(self.slots),
                                   tasks=schedule_plan.plan_tasks(self.r, "sound"),
                                   slots=self.slots, last_served={}, actor_id=ADMIN)
        state = self.call()
        self.r.on_change = Mock()
        history = self.call("history")["items"]
        self.assertEqual(len(history), before + 1)
        self.assertIn("Пересчитан", history[0]["title"])
        with patch("bot.schedule_plan.plan_png", return_value=b"png") as render:
            self.assertEqual(self.call("picture", state), {"png": "cG5n"})
            self.assertTrue(render.call_args.kwargs["working"])
            with self.assertRaises(EditorConflict):
                self.call("picture")
            for action in ("history", "picture"):
                with self.assertRaises(PermissionError):
                    self.call(action, state, actor=888)
            render.assert_called_once()
        self.r.on_change.assert_not_called()

    def test_previous_dates_use_approved_snapshot_and_count_distinct_days(self):
        day = "2026-12-27"
        self.r.import_excel_plan(ADMIN, "sound", "2026-12", dates=[day],
                                 tasks=schedule_plan.plan_tasks(self.r, "sound"),
                                 slots={day: {ROLE: ["A"], OTHER: ["A"]}}, days={})
        self.assertEqual(self.call()["previous_dates"], {"A": [day]})

    def test_migrated_excel_dates_require_a_matching_contact_at_approval(self):
        from bot import identity_catalog, identity_sync

        day = "2026-12-27"
        self.r.import_excel_plan(ADMIN, "sound", "2026-12", dates=[day],
                                 tasks=schedule_plan.plan_tasks(self.r, "sound"),
                                 slots={day: {ROLE: ["A", "B", "C"], OTHER: ["A", "D"]}}, days={})
        with self.r._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # A second contact with the same spelling must block even a task-specific match.
            db.execute("INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                       "VALUES ('sound',?,'C',999,?,'2020-01-01')", (OTHER, ADMIN))
            db.execute("UPDATE responsible_contacts SET updated_at='2035-01-01' WHERE name='B'")
            db.execute("UPDATE service_members SET updated_at='2035-01-01' WHERE name='D'")
            identity_catalog.create_catalog(db)
            identity_catalog.backfill_catalog(db)
            identity_sync.prepare(db)
        self.assertEqual(self.call()["previous_dates"], {"A": [day]})
        # A fresh poll draft must not remove dates from the still-approved Excel version.
        self.r.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(self.r, "sound"),
            slots={day: {ROLE: ["B"], OTHER: ["D"]}}, last_served={}, days={},
        )
        self.assertEqual(self.r.get_schedule_plan("sound", "2026-12")["source"], "poll")
        self.assertEqual(self.call()["previous_dates"], {"A": [day]})
        with self.r._connection() as db:
            self.assertEqual(schedule_plan.membership_calendar(db, "sound", "2026-12"), ({}, {}))
        self.r.set_replacement("sound", day, ROLE, "A", "Гость", None, "", "admin", ADMIN)
        self.assertEqual(self.call()["previous_dates"], {"A": [day]})
        self.r.set_replacement("sound", day, OTHER, "A", "Гость", None, "", "admin", ADMIN)
        self.assertEqual(self.call()["previous_dates"], {})

    def test_excel_import_after_migration_keeps_history_during_recalculation(self):
        from bot import identity_catalog, identity_sync

        with self.r._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            identity_catalog.create_catalog(db)
            identity_catalog.backfill_catalog(db)
            identity_sync.prepare(db)
        day = "2026-12-27"
        tasks = schedule_plan.plan_tasks(self.r, "sound")
        self.r.import_excel_plan(ADMIN, "sound", "2026-12", dates=[day], tasks=tasks,
                                 slots={day: {ROLE: ["A"], OTHER: ["D"]}}, days={})
        self.assertEqual(self.call()["previous_dates"], {"A": [day], "D": [day]})
        self.r.save_schedule_draft("sound", "2026-12", run_id=None, dates=[day], tasks=tasks,
                                   slots={day: {ROLE: ["B"], OTHER: ["D"]}}, last_served={}, days={})
        self.assertEqual(self.call()["previous_dates"], {"A": [day], "D": [day]})

    def test_calendar_load_includes_neighboring_approvals_and_ignores_external_substitute(self):
        day = "2026-12-27"
        self.r.import_excel_plan(ADMIN, "sound", "2026-12", dates=[day],
                                 tasks=schedule_plan.plan_tasks(self.r, "sound"),
                                 slots={day: {ROLE: ["A"], OTHER: ["B", "D"]}},
                                 days={day: {"B": 6}})
        self.r.set_replacement("sound", day, ROLE, "A", "Гость", None, "", "admin", ADMIN)
        self.draft(days={ONE: {"A": -3}})
        data = self.call()
        self.assertEqual(data["previous_dates"], {"D": [day]})
        self.assertEqual(data["current_dates"]["B"], ["2027-01-02", TWO])
        self.assertNotIn("A", data["current_dates"])
        loads = {card["key"]: card["load"] for card in data["people"]}
        self.assertEqual((loads["A"], loads["B"]), (0, 2))
        self.assertEqual(data["slot_dates"][ONE][ROLE]["A"], "2026-12-31")

    def test_load_empty_no_writes_or_data_from_other_services(self):
        self.r.on_change = Mock()
        result = execute(self.r, ADMIN, "sound", "2027-02", {"action": "load"})
        self.assertEqual((result["status"], result["people"], result["slots"]), ("empty", [], {}))
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-02"))
        self.r.add_service_admin(ADMIN, "kitchen", 888)
        self.r.on_change.reset_mock()
        with self.assertRaises(PermissionError):
            self.call(actor=888)
        with self.assertRaises(PermissionError):
            self.call(actor=True)
        self.r.on_change.assert_not_called()

    def test_preview_undo_save_and_audit_only_selected_assignment(self):
        self.r.on_change = Mock()
        load = self.call()
        self.assertEqual(load["source"], "auto")
        self.assertEqual(load["status"], "draft")
        result = self.call("preview", load, operations=[self.replace()])
        self.assertEqual(result["slots"][ONE], {ROLE: ["C"], OTHER: ["D"]})
        self.assertEqual(result["version"], load["version"])
        self.assertEqual(self.call("preview", result, operations=[])["slots"], self.slots)
        self.r.on_change.assert_not_called()
        saved = self.call("save", result, operations=[self.replace()])
        self.r.on_change.assert_called_once_with()
        self.assertEqual(saved["version"], self.call()["version"])
        self.assertIsNone(self.stored()["approved"])
        self.assertEqual(self.stored()["slots"], result["slots"])
        with self.r._connection() as db:
            row = db.execute("SELECT * FROM configuration_audit WHERE action='schedule_editor_save'").fetchone()
        self.assertEqual((row["actor_id"], row["service_id"]), (ADMIN, "sound"))
        details = json.loads(row["details_json"])
        self.assertEqual(details["changes"], [{"day": ONE, "task": ROLE, "before": ["A"], "after": ["C"]}])
        self.assertEqual((details["month"], details["source"]), (MONTH, "web"))

    def test_swap_is_atomic_and_does_not_transfer_another_role_or_one_off_day(self):
        key = task_day_key("A", ROLE)
        self.draft(days={ONE: {key: -2, "D": -1}})
        swap = {"op": "swap", "day": ONE, "task": ROLE, "person": "A", "other_day": TWO, "other_person": "B"}
        load = self.call()
        self.assertEqual(load["days"][ONE][ROLE], "01.01")
        for bad in ({"other_day": ONE}, {"other_person": "C"}, {"task": OTHER}, {"other_day": "2027-02-14"}):
            with self.assertRaises(ValueError):
                self.call("save", load, operations=[{**swap, **bad}])
        self.assertEqual(self.stored()["slots"], self.slots)
        result = self.call("save", load, operations=[swap])
        self.assertEqual(result["slots"], {ONE: {ROLE: ["B"], OTHER: ["D"]}, TWO: {ROLE: ["A"], OTHER: ["D"]}})
        self.assertEqual(self.stored()["days"], {ONE: {"D": -1}})

    @staticmethod
    def cross_swap(**overrides):
        return {
            "op": "swap_tasks", "day": ONE, "task": ROLE, "person": "A",
            "other_day": ONE, "other_task": OTHER, "other_person": "D",
            "confirm_cross_task": True, **overrides,
        }

    def test_cross_swap_same_day_preserves_personal_days_and_published_schedule(self):
        self.slots[ONE][ROLE].append("C")
        self.draft(days={ONE: {
            "A": -1, "D": 1, task_day_key("A", ROLE): -2,
            task_day_key("D", OTHER): 2, task_day_key("C", ROLE): -3,
        }})
        self.r.approve_schedule_plan(
            ADMIN, "sound", MONTH, self.slots, days=self.stored()["days"],
            chat_id=-10002, message_id=12, message_ids=[12, 13],
        )
        state = self.call("create", self.call())
        before = self.stored()
        people = self.r.readiness_people("sound")
        self.assertEqual(state["person_periods"][ONE], {
            ROLE: {"A": "01.01", "C": "31.12"}, OTHER: {"D": "05.01"},
        })
        preview = self.call("preview", state, operations=[self.cross_swap()])
        self.assertEqual(preview["slots"], {ONE: {ROLE: ["D", "C"], OTHER: ["A"]}, TWO: self.slots[TWO]})
        self.assertEqual(preview["days"][ONE][OTHER], "02.01")
        self.assertIn("D — 04.01", preview["days"][ONE][ROLE])
        self.assertIn("C — 31.12", preview["days"][ONE][ROLE])
        self.assertEqual(preview["person_periods"][ONE], {
            ROLE: {"D": "04.01", "C": "31.12"}, OTHER: {"A": "02.01"},
        })
        self.assertTrue(any("нет допуска" in item for item in preview["warnings"]))
        self.assertEqual(self.stored(), before)
        saved = self.call("save", state, operations=[self.cross_swap()])
        self.assertEqual(saved["status"], "draft")
        self.assertEqual(saved["slots"], preview["slots"])
        self.assertEqual(self.stored()["days"], {ONE: {"A": -1, "D": 1, task_day_key("C", ROLE): -3}})
        for field in ("approved", "approved_days", "approved_slot_days", "approved_at", "message_ids"):
            self.assertEqual(self.stored()[field], before[field])
        self.assertEqual(self.r.readiness_people("sound"), people)
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", saved)
        with self.r._connection() as db:
            row = db.execute("SELECT details_json FROM configuration_audit WHERE action='schedule_editor_save'").fetchone()
        changes = json.loads(row["details_json"])["changes"]
        self.assertCountEqual(changes, [
            {"day": ONE, "task": ROLE, "before": ["A", "C"], "after": ["D", "C"]},
            {"day": ONE, "task": OTHER, "before": ["D"], "after": ["A"]},
        ])

    def test_cross_swap_between_dates_preserves_unselected_duties_and_their_days(self):
        self.slots[ONE][OTHER] = ["A"]
        self.slots[TWO][ROLE] = ["D"]
        keep = {ONE: {"A": -1, task_day_key("A", OTHER): 1}, TWO: {"D": 2}}
        self.draft(days={
            ONE: {**keep[ONE], task_day_key("A", ROLE): -2},
            TWO: {**keep[TWO], task_day_key("D", OTHER): 1},
        })
        saved = self.call("save", self.call(), operations=[self.cross_swap(other_day=TWO)])
        self.assertEqual(saved["slots"], {ONE: {ROLE: ["D"], OTHER: ["A"]}, TWO: {ROLE: ["D"], OTHER: ["A"]}})
        self.assertEqual(self.stored()["days"], keep)
        self.assertIsNone(self.stored()["approved"])

    def test_cross_swap_requires_exact_confirmation_and_two_real_assignments(self):
        load, before = self.call(), self.stored()
        unconfirmed = self.cross_swap()
        del unconfirmed["confirm_cross_task"]
        for op in [unconfirmed, *(self.cross_swap(confirm_cross_task=x) for x in (False, None, 1, "true"))]:
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, "Подтвердите обмен"):
                self.call("save", load, operations=[op])
        for bad in (
            {"other_day": "2027-02-14"}, {"other_task": None}, {"other_task": []},
            {"other_task": "Нет задачи"}, {"other_person": "C"}, {"person": "B"},
            {"other_person": "A"}, {"other_task": ROLE, "other_person": "B"},
            {"op": "swap", "other_day": TWO, "other_person": "B"},
            {"other_task": ROLE, "other_day": TWO, "other_person": "B"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call("save", load, operations=[self.cross_swap(**bad)])
        with self.assertRaises(ValueError):
            self.call("save", load, operations=[self.cross_swap(), self.cross_swap()])
        self.assertEqual(self.stored(), before)

    def test_cross_swap_rejects_duplicate_or_departed_person_on_either_side(self):
        for first, second in (
            (["A", "D"], ["D"]), (["A"], ["D", "A"]),
            (["A", "A"], ["D"]), (["A"], ["D", "D"]),
            (["Гость"], ["D"]), (["A"], ["Гость"]),
        ):
            self.slots[ONE] = {ROLE: first, OTHER: second}
            self.draft()
            op = self.cross_swap(person=first[0], other_person=second[0])
            with self.subTest(first=first, second=second), self.assertRaises(ValueError):
                self.call("save", self.call(), operations=[op])
            self.assertEqual(self.stored()["slots"], self.slots)

    def test_cross_swap_rechecks_rights_version_and_both_active_tasks(self):
        self.r.add_service_admin(ADMIN, "sound", 888)
        state = self.call(actor=888)
        self.r.remove_service_admin(ADMIN, "sound", 888)
        with self.assertRaises(PermissionError):
            self.call("save", state, actor=888, operations=[self.cross_swap()])
        for task in (ROLE, OTHER):
            state = self.call()
            self.r.set_service_task_enabled(ADMIN, "sound", task, False)
            with self.assertRaises(EditorConflict):
                self.call("save", state, operations=[self.cross_swap()])
            self.assertFalse(next(item["enabled"] for item in self.call()["tasks"] if item["name"] == task))
            with self.assertRaisesRegex(ValueError, "действующие задачи"):
                self.call("save", self.call(), operations=[self.cross_swap()])
            self.r.set_service_task_enabled(ADMIN, "sound", task, True)
        self.assertEqual(self.stored()["slots"], self.slots)

    def test_disabled_task_rejects_all_manual_changes_but_keeps_saved_assignments(self):
        state = self.call()
        self.r.set_service_task_enabled(ADMIN, "sound", ROLE, False)
        fresh = self.call()
        self.assertEqual(fresh["slots"], self.slots)
        before = self.stored()
        for operation in (self.replace(), dict(self.replace(), op="add", over_limit=True),
                          dict(op="remove", day=ONE, task=ROLE, person="A"),
                          dict(op="swap", day=ONE, task=ROLE, person="A", other_day=TWO, other_person="B")):
            for action in ("preview", "save", "approve"):
                with self.subTest(operation=operation, action=action):
                    with self.assertRaises(EditorConflict):
                        self.call(action, state, operations=[operation])
                    with self.assertRaisesRegex(ValueError, "выключена|действующие задачи"):
                        self.call(action, fresh, operations=[operation])
        self.assertEqual(self.stored(), before)
        saved = self.call("save", fresh, operations=[dict(self.replace(), task=OTHER, person="D")])
        self.assertEqual(saved["slots"][ONE], {ROLE: ["A"], OTHER: ["C"]})

    def test_swap_legacy_task_alias_follows_catalog_and_preserves_saved_spelling(self):
        alias = "Сборка оборудования"
        for slots in self.slots.values():
            slots[alias] = slots.pop(OTHER)
        tasks = [{**task, "name": alias} if task["name"] == OTHER else task
                 for task in schedule_plan.plan_tasks(self.r, "sound")]
        self.draft(tasks=tasks)
        self.r.set_service_member_tasks(ADMIN, "sound", "C", [ROLE])
        roster = self.r.readiness_people("sound")
        state = self.call()
        self.assertTrue(next(task["enabled"] for task in state["tasks"] if task["name"] == alias))
        qualified = {person["key"] for person in state["people"] if alias in person["tasks"]}
        self.assertEqual(qualified, {"A", "B", "D"})
        self.assertFalse(any("нет допуска" in text for text in state["warnings"]))
        op = self.cross_swap(other_task=alias)
        preview = self.call("preview", state, operations=[op])
        self.assertEqual(preview["slots"][ONE], {ROLE: ["D"], alias: ["A"]})
        self.assertEqual([text for text in preview["warnings"] if "нет допуска" in text], [
            f"{ONE} · {ROLE}: у «D» нет допуска к задаче.",
        ])
        saved = self.call("save", state, operations=[op])
        self.assertEqual(saved["warnings"], preview["warnings"])
        self.assertEqual(self.stored()["slots"][ONE], {ROLE: ["D"], alias: ["A"]})
        self.assertEqual(self.r.readiness_people("sound"), roster)
        self.r.set_service_task_enabled(ADMIN, "sound", OTHER, False)
        state = self.call()
        self.assertFalse(next(task["enabled"] for task in state["tasks"] if task["name"] == alias))
        self.assertFalse(any(alias in person["tasks"] for person in state["people"]))
        with self.assertRaisesRegex(ValueError, "действующие задачи"):
            self.call("save", state, operations=[{**op, "person": "D", "other_person": "A"}])
        with self.assertRaisesRegex(ValueError, "выключена"):
            self.call("save", state, operations=[dict(self.replace(), task=alias)])

    def test_swap_implicit_task_between_dates_for_service_without_catalog(self):
        self.r.set_service_enabled(ADMIN, "books", True)
        for i, key in enumerate("AB", 111):
            self.r.bind_service_member(ADMIN, "books", key, i)
        tasks = schedule_plan.plan_tasks(self.r, "books")
        self.assertTrue(tasks[0]["implicit"])
        task = tasks[0]["name"]
        self.r.save_schedule_draft(
            "books", MONTH, run_id=None, dates=[ONE, TWO], tasks=tasks, last_served={},
            slots={ONE: {task: ["A"]}, TWO: {task: ["B"]}},
        )
        state = execute(self.r, ADMIN, "books", MONTH, {"action": "load"})
        self.assertTrue(state["tasks"][0]["enabled"])
        saved = execute(self.r, ADMIN, "books", MONTH, {
            "action": "save", "version": state["version"], "operations": [{
                "op": "swap", "day": ONE, "task": task, "person": "A", "other_day": TWO, "other_person": "B",
            }],
        })
        self.assertEqual(saved["slots"], {ONE: {task: ["B"]}, TWO: {task: ["A"]}})

    def test_minimum_limit_and_approval_require_exact_confirmation(self):
        load = self.call()
        add = {"op": "add", "day": ONE, "task": ROLE, "new_person": "C"}
        remove = {"op": "remove", "day": TWO, "task": ROLE, "person": "B"}
        for bad in (add, dict(add, over_limit=1), self.replace("Гость"), self.replace("A")):
            with self.assertRaises(ValueError):
                self.call("save", load, operations=[bad])
        operations = [dict(add, over_limit=True), remove]
        preview = self.call("preview", load, operations=operations)
        self.assertEqual({issue["day"] for issue in preview["issues"]}, {ONE, TWO})
        for warnings in ([], ["OK"], preview["warnings"][:-1]):
            with self.assertRaisesRegex(ValueError, "предупреждения"):
                self.call("approve", load, operations=operations, acknowledged_warnings=warnings)
        self.assertEqual(self.stored()["slots"], self.slots)
        approved = self.call("approve", load, operations=operations, acknowledged_warnings=preview["warnings"])
        self.assertEqual(approved["approved"], preview["slots"])
        self.assertEqual(self.stored()["tasks"][0]["max"], 1)

    def test_swap_overlapping_duties_requires_explicit_confirmation(self):
        self.slots[ONE][OTHER] = ["B"]
        self.draft()
        swap = {"op": "swap", "day": ONE, "task": ROLE, "person": "A", "other_day": TWO, "other_person": "B"}
        saved = self.call("save", self.call(), operations=[swap])
        self.assertFalse(saved["errors"])
        self.assertTrue(any("занят" in warning for warning in saved["warnings"]))
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", saved)
        self.assertIsNone(self.stored()["approved"])
        approved = self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        self.assertEqual(approved["approved"][ONE], {ROLE: ["B"], OTHER: ["B"]})

    def test_existing_unqualified_assignment_over_limit_is_confirmable(self):
        self.slots[ONE][ROLE].append("D")
        self.draft()
        self.publish()
        draft = self.call("create", self.call())
        op = dict(self.replace("C"), task=OTHER, person="D")
        preview = self.call("preview", draft, operations=[op])
        self.assertFalse(preview["errors"])
        self.assertTrue(any("нет допуска" in w for w in preview["warnings"]))
        self.assertTrue(any("превышен максимум" in w for w in preview["warnings"]))
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", draft, operations=[op], acknowledged_warnings=preview["warnings"][:-1])
        final = self.call("approve", draft, operations=[op], acknowledged_warnings=preview["warnings"])
        self.assertEqual(final["approved"][ONE], {ROLE: ["A", "D"], OTHER: ["C"]})
        self.assertEqual(next(p["tasks"] for p in final["people"] if p["key"] == "D"), [OTHER])
        self.assertFalse(self.stored()["approval_warnings"])

    def test_new_unqualified_assignment_and_double_duty_need_confirmation(self):
        load = self.call()
        op = self.replace("D")
        preview = self.call("preview", load, operations=[op])
        self.assertFalse(preview["errors"])
        for expected in ("нет допуска", "занят"):
            self.assertTrue(any(expected in w for w in preview["warnings"]))
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", load, operations=[op])
        final = self.call("approve", load, operations=[op], acknowledged_warnings=preview["warnings"])
        self.assertEqual(final["approved"][ONE], {ROLE: ["D"], OTHER: ["D"]})

    def test_create_after_namesake_rekeys_approved_identity_and_personal_and_task_days(self):
        self.slots[ONE][ROLE] = ["D"]
        self.draft(days={ONE: {"D": -1, task_day_key("D", ROLE): -3}, TWO: {"D": -2}})
        loaded = self.call()
        self.call("approve", loaded, acknowledged_warnings=loaded["warnings"])
        original = self.stored()
        with self.r._connection() as db:
            self.r._write_contact(db, ADMIN, "sound", ROLE, "D", 515, "")
        key = "D · 114"
        draft = self.call("create", self.call())
        self.assertEqual(draft["errors"], [])
        self.assertEqual(draft["changes"], [])
        self.assertEqual(draft["slots"][ONE], {ROLE: [key], OTHER: [key]})
        self.assertEqual(draft["slots"][TWO][OTHER], [key])
        self.assertEqual(draft["days"][ONE], {ROLE: "31.12", OTHER: "02.01"})
        self.assertEqual(self.stored()["days"], {ONE: {key: -1, task_day_key(key, ROLE): -3}, TWO: {key: -2}})
        for field in ("approved", "approved_days", "approved_slot_days", "approved_fixed_days"):
            self.assertEqual(self.stored()[field], original[field])
        op = dict(self.replace("C"), day=TWO, person="B")
        preview = self.call("preview", draft, operations=[op])
        self.call("approve", draft, operations=[op], acknowledged_warnings=preview["warnings"])
        self.assertEqual(self.stored()["approved_one_off"][0]["telegram_id"], 114)
        self.assertEqual(self.stored()["approved_slot_days"][ONE][ROLE], {key: -3})

    def test_approved_replacements_keep_the_new_owner_of_an_old_roster_key(self):
        self.slots[ONE] = {ROLE: ["D"], OTHER: ["A"]}
        self.slots[TWO][OTHER] = ["A"]
        self.draft()
        loaded = self.call()
        self.call("approve", loaded, acknowledged_warnings=loaded["warnings"])
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[ROLE])
        self.r.set_replacement("sound", ONE, ROLE, "D", "C", 113, "", "admin", ADMIN)
        self.r.set_replacement("sound", TWO, ROLE, "B", "D", 515, "", "admin", ADMIN)
        approved = self.call()
        self.assertEqual(approved["slots"][ONE][ROLE], ["C"])
        self.assertEqual(approved["slots"][TWO][ROLE], ["D"])
        draft = self.call("create", approved)
        self.assertEqual(draft["slots"], approved["slots"])
        self.assertEqual(draft["errors"], [])
        self.assertEqual(self.stored()["approved"][ONE][ROLE], ["D"])

    def test_create_does_not_transfer_departed_person_to_new_owner_of_same_name(self):
        saved = self.call("save", self.call(), operations=[self.replace("D")])
        self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[OTHER])
        draft = self.call("create", self.call())
        self.assertNotEqual(draft["slots"][ONE][ROLE], ["D"])
        self.assertTrue(any("нет в составе" in message for message in draft["errors"]))
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.call("approve", draft, acknowledged_warnings=draft["warnings"])
        self.assertEqual(self.stored()["approved_one_off"][0]["telegram_id"], 114)
        self.r.bind_service_member(ADMIN, "sound", "D", 114, tasks=[OTHER])
        restored = self.call()
        self.assertEqual(restored["slots"][ONE][ROLE], ["D"])
        self.assertEqual(restored["errors"], [])

    def test_saving_invalid_draft_keeps_missing_owners_until_each_account_returns(self):
        self.draft(days={ONE: {"D": -1}, TWO: {task_day_key("D", OTHER): -2}})
        self.call("save", self.call())
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[OTHER])
        invalid = self.call("save", self.call(), operations=[self.replace("C")])
        self.assertEqual(len(invalid["errors"]), 2)
        self.assertEqual(invalid["slots"][ONE][ROLE], ["C"])
        former, = invalid["slots"][TWO][OTHER]
        replace = {"op": "replace", "day": TWO, "task": OTHER, "person": former, "new_person": "D"}
        self.call("save", invalid, operations=[replace])

        self.r.bind_service_member(ADMIN, "sound", "D", 516, tasks=[OTHER])
        invalid = self.call("save", self.call())
        self.assertEqual(len(invalid["errors"]), 2)
        self.assertNotEqual(invalid["slots"][ONE][OTHER], invalid["slots"][TWO][OTHER])
        self.assertEqual({o["sunday"]: o["telegram_id"] for o in self.stored()["editor_owners"]
                          if o["task"] == OTHER}, {ONE: 114, TWO: 515})
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.call("approve", invalid, acknowledged_warnings=invalid["warnings"])

        self.r.bind_service_member(ADMIN, "sound", "D", 114, tasks=[OTHER])
        partial = self.call()
        self.assertEqual(partial["slots"][ONE][OTHER], ["D"])
        self.assertEqual(partial["slots"][TWO][OTHER], invalid["slots"][TWO][OTHER])
        self.assertEqual(len(partial["errors"]), 1)
        with self.r._connection() as db:
            self.r._write_contact(db, ADMIN, "sound", ROLE, "D", 515, "")
        restored = self.call()
        self.assertEqual(restored["errors"], [])
        self.assertEqual(restored["slots"][ONE][OTHER], ["D · 114"])
        self.assertEqual(restored["slots"][TWO][OTHER], ["D · 515"])
        self.assertEqual(restored["days"][ONE][OTHER], "02.01")
        self.assertEqual(restored["days"][TWO][OTHER], "10.01")
        self.call("approve", restored, acknowledged_warnings=restored["warnings"])
        self.assertEqual(self.stored()["approved_days"], {ONE: {"D · 114": -1}})
        self.assertEqual(self.stored()["approved_one_off"][0]["telegram_id"], 515)

    def test_saved_draft_blocks_rebound_account_until_explicit_replacement(self):
        for day in self.slots:
            self.slots[day][OTHER] = ["C"]
        self.draft()
        saved = self.call("save", self.call(), operations=[self.replace("D")])
        self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        copied = self.call("create", self.call())
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[OTHER])
        with self.assertRaises(EditorConflict):
            self.call("approve", copied, acknowledged_warnings=copied["warnings"])
        loaded = self.call()
        old, = loaded["slots"][ONE][ROLE]
        self.assertNotEqual(old, "D")
        self.assertEqual(loaded["changes"], [])
        self.assertIn("«D» нет в составе", loaded["errors"][0])
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.call("approve", loaded, acknowledged_warnings=loaded["warnings"])
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.r.approve_schedule_without_publication(
                ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(self.stored()),
                expected_editor_version=loaded["version"], editor_warnings=loaded["warnings"],
            )
        self.assertEqual(self.stored()["approved_one_off"][0]["telegram_id"], 114)
        changed = self.call("save", loaded, operations=[dict(self.replace("D"), person=old)])
        self.assertEqual(changed["errors"], [])
        reloaded = self.call()
        self.assertEqual(reloaded["slots"][ONE][ROLE], ["D"])
        self.call("approve", reloaded, acknowledged_warnings=reloaded["warnings"])
        self.assertEqual(self.stored()["approved_one_off"][0]["telegram_id"], 515)
        self.assertNotIn("editor_owners", self.stored())

    def test_telegram_reassignment_updates_only_the_selected_draft_owner(self):
        self.draft(days={ONE: {"D": -1}, TWO: {task_day_key("D", OTHER): -2}})
        self.call("save", self.call())

        def assign(day, keys):
            slots = self.stored()["slots"]
            slots[day][OTHER] = keys
            return self.r.set_schedule_slots(ADMIN, "sound", MONTH, slots, validate_new_people=True)

        removed = assign(ONE, [])
        self.assertEqual([o["sunday"] for o in removed["editor_owners"] if o["key"] == "D"], [TWO])
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[OTHER])
        mixed = assign(ONE, ["D"])
        self.assertEqual({o["sunday"]: o["telegram_id"] for o in mixed["editor_owners"] if o["key"] == "D"},
                         {ONE: 515, TWO: 114})
        loaded = self.call()
        self.assertEqual(loaded["slots"][ONE][OTHER], ["D"])
        self.assertNotEqual(loaded["slots"][TWO][OTHER], ["D"])
        self.assertEqual(loaded["days"][ONE][OTHER], "03.01")
        self.assertEqual(loaded["days"][TWO][OTHER], "08.01")
        self.assertEqual(len(loaded["errors"]), 1)
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.r.approve_schedule_without_publication(
                ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(mixed),
                expected_editor_version=loaded["version"], editor_warnings=loaded["warnings"],
            )
        assign(TWO, [])
        reassigned = assign(TWO, ["D"])
        loaded = self.call()
        self.assertEqual(loaded["errors"], [])
        approved = self.r.approve_schedule_without_publication(
            ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(reassigned),
            expected_editor_version=loaded["version"], editor_warnings=loaded["warnings"],
        )
        self.assertEqual(approved["approved"], self.slots)
        self.assertEqual(approved["approved_days"], {})

    def test_telegram_new_assignment_does_not_replace_owner_of_another_duty(self):
        self.slots[ONE] = {ROLE: ["D"], OTHER: ["A"]}
        self.draft(days={ONE: {"D": -1}})
        self.call("save", self.call())
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[ROLE, OTHER])
        self.slots[ONE][OTHER] = ["D"]
        self.r.set_schedule_slots(ADMIN, "sound", MONTH, self.slots, validate_new_people=True)
        loaded = self.call()
        self.assertEqual(loaded["slots"][ONE][OTHER], ["D"])
        self.assertNotEqual(loaded["slots"][ONE][ROLE], ["D"])
        self.assertEqual(loaded["days"][ONE], {ROLE: "02.01", OTHER: "03.01"})
        self.r.bind_service_member(ADMIN, "sound", "D", 516, tasks=[ROLE, OTHER])
        rebound = self.call()
        self.assertNotEqual(rebound["slots"][ONE][OTHER], ["D"])
        self.assertEqual(rebound["days"][ONE], loaded["days"][ONE])

    def test_duty_candidates_and_save_do_not_count_rebound_name_as_team_member(self):
        self.slots[ONE] = {ROLE: ["A", "C"], OTHER: []}
        self.slots[TWO] = {ROLE: ["B"], OTHER: ["B"]}
        for mode in ("required", "preferred"):
            with self.subTest(mode=mode):
                self.r.set_task_dependency(ADMIN, "sound", OTHER, [ROLE], mode=mode)
                self.r.bind_service_member(ADMIN, "sound", "A", 111, tasks=[ROLE, OTHER])
                self.draft()
                self.call("save", self.call())
                self.r.bind_service_member(ADMIN, "sound", "A", 515, tasks=[ROLE, OTHER])
                plan = self.stored()
                summary = schedule_plan.plan_summary(self.r, plan, None)
                free, quiet, rest = schedule_plan.candidates(plan, summary, ONE, OTHER)
                self.assertEqual(free[0], "C")
                self.assertEqual("A" in free + quiet + rest, mode == "preferred")
                plan["slots"][ONE][OTHER] = ["A"]
                if mode == "required":
                    with self.assertRaisesRegex(ValueError, "не входит в смену"):
                        self.r.set_schedule_slots(ADMIN, "sound", MONTH, plan["slots"], validate_new_people=True)
                    self.assertEqual(self.stored()["slots"], self.slots)
                else:
                    updated = self.r.set_schedule_slots(ADMIN, "sound", MONTH, plan["slots"], validate_new_people=True)
                    self.assertEqual({o["task"]: o["telegram_id"] for o in updated["editor_owners"]
                                      if o["sunday"] == ONE and o["key"] == "A"}, {ROLE: 111, OTHER: 515})

    def test_telegram_can_clear_missing_duties_one_sunday_at_a_time_after_rebind(self):
        self.r.set_task_dependency(ADMIN, "sound", OTHER, [ROLE], mode="required")
        self.slots = {day: {ROLE: ["A"], OTHER: ["A"]} for day in (ONE, TWO)}
        self.draft()
        self.call("save", self.call())
        self.r.bind_service_member(ADMIN, "sound", "A", 515, tasks=[ROLE, OTHER])

        def edit(day, duty, team=None):
            slots = self.stored()["slots"]
            slots[day][OTHER] = duty
            if team is not None:
                slots[day][ROLE] = team
            return self.r.set_schedule_slots(ADMIN, "sound", MONTH, slots)

        with self.assertRaisesRegex(ValueError, "нет допуска"):
            edit(ONE, ["A"])
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            edit(ONE, ["B"])
        self.r.set_service_member_tasks(ADMIN, "sound", "C", [ROLE])
        with self.assertRaisesRegex(ValueError, "нет допуска"):
            edit(ONE, ["C"], ["C"])
        self.assertEqual(self.stored()["slots"], self.slots)
        partial = edit(ONE, [])
        self.assertEqual(partial["slots"][TWO], self.slots[TWO])
        self.assertEqual([o["telegram_id"] for o in partial["editor_owners"]], [111, 111, 111])
        state = self.call()
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.call("approve", state, acknowledged_warnings=state["warnings"])
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            edit(ONE, ["A"])
        self.assertEqual(self.stored()["slots"], partial["slots"])
        cleared = edit(TWO, [])
        self.assertEqual(cleared["slots"], {day: {ROLE: ["A"], OTHER: []} for day in (ONE, TWO)})

    def test_parked_history_follows_returning_account_after_approval(self):
        self.call("save", self.call())
        with self.r._connection() as db:
            db.execute("""UPDATE schedule_plans SET last_served_json='{"A":"2026-12-27"}'""")
        saved = self.call("save", self.call(), operations=[self.replace()])
        self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        plan = self.r.set_schedule_slots(ADMIN, "sound", MONTH, self.slots)
        people = self.r.readiness_people("sound")
        self.assertFalse(plan["editor_draft"])
        self.assertEqual(schedule_plan.draft_display(plan, people)["last_served"]["A"], "2026-12-27")
        self.r.bind_service_member(ADMIN, "sound", "A", 515, tasks=[ROLE])
        people = self.r.readiness_people("sound")
        self.assertNotIn("A", schedule_plan.draft_display(plan, people)["last_served"])

    def test_web_removal_rebases_previous_owner_with_history(self):
        with self.r._connection() as db:
            self.r._write_contact(db, ADMIN, "sound", OTHER, "A", 515, "")
        self.slots[ONE][ROLE] = ["A · 111"]
        self.draft()
        self.call("save", self.call())
        with self.r._connection() as db:
            db.execute("""UPDATE schedule_plans SET last_served_json='{"A · 111":"2026-12-27"}'""")
            db.execute("DELETE FROM responsible_contacts WHERE telegram_id=515")
        self.call("save", self.call(), operations=[self.replace()])
        self.assertNotIn("A", self.stored()["last_served"])
        self.assertEqual(list(self.stored()["last_served"].values()), ["2026-12-27"])

    def test_original_history_survives_removal_of_second_account_with_same_key(self):
        self.slots = {ONE: {ROLE: ["A"]}, TWO: {ROLE: []}}
        self.draft()
        self.call("save", self.call())
        with self.r._connection() as db:
            db.execute("""UPDATE schedule_plans SET last_served_json='{"A":"2026-10-18"}'
                          WHERE service_id='sound' AND month=?""", (MONTH,))
        self.r.bind_service_member(ADMIN, "sound", "A", 515, tasks=[ROLE])
        for keys in (["A"], [], ["A"]):
            slots = self.stored()["slots"]
            slots[TWO][ROLE] = keys
            plan = self.r.set_schedule_slots(ADMIN, "sound", MONTH, slots)
            shown = schedule_plan.draft_display(plan, self.r.readiness_people("sound"))
            original, = shown["slots"][ONE][ROLE]
            self.assertNotEqual(original, "A")
            self.assertEqual(shown["last_served"], {original: "2026-10-18"})

    def test_ambiguous_history_is_not_shared_between_draft_owners(self):
        plan = {
            "editor_draft": True, "days": {}, "last_served": {"A": "2026-10-18"},
            "slots": {ONE: {ROLE: ["A"], OTHER: ["A"]}},
            "editor_owners": [
                {"sunday": ONE, "task": task, "key": "A", "name": "A", "telegram_id": uid}
                for task, uid in ((ROLE, 111), (OTHER, 515))
            ],
        }
        people = [{"key": "A", "name": "A", "in_roster": True, "telegram_id": 515}]
        shown = schedule_plan.draft_display(plan, people)
        self.assertEqual(shown["last_served"], {})
        self.assertEqual(plan["last_served"], {"A": "2026-10-18"})

    def test_preferred_duty_warns_when_either_side_changes_in_draft(self):
        self.r.set_task_dependency(ADMIN, "sound", OTHER, [ROLE], mode="preferred")
        self.slots = {ONE: {ROLE: ["A"], OTHER: ["A"]}, TWO: {ROLE: ["B"], OTHER: ["B"]}}
        self.draft()
        state = self.call()
        for task, outside in ((ROLE, "A"), (OTHER, "C")):
            with self.subTest(task=task):
                ops = [dict(self.replace(), task=task)]
                preview = self.call("preview", state, operations=ops)
                added = [i for i in preview["issues"] if i not in state["issues"]]
                self.assertEqual([(i["day"], i["task"], i["level"]) for i in added],
                                 [(ONE, OTHER, "warning")])
                self.assertIn(outside, added[0]["text"])
                self.assertIn("желательная", added[0]["text"])
                self.assertEqual(self.stored()["slots"], self.slots)
        with self.assertRaisesRegex(ValueError, "подтвердите"):
            self.call("approve", state, operations=ops, acknowledged_warnings=state["warnings"])
        self.call("approve", state, operations=ops, acknowledged_warnings=preview["warnings"])
        self.assertEqual(self.stored()["slots"][ONE], {ROLE: ["A"], OTHER: ["C"]})

    def test_preferred_duty_keeps_link_with_another_anchor_on_same_day(self):
        self.r.add_service_task(ADMIN, "sound", "Дежурный")
        self.r.set_service_member_tasks(ADMIN, "sound", "A", [ROLE, OTHER, "Дежурный"])
        self.r.set_task_dependency(ADMIN, "sound", "Дежурный", [ROLE, OTHER], mode="preferred")
        self.slots = {ONE: {ROLE: ["A"], OTHER: ["A"], "Дежурный": ["A"]}}
        self.draft()
        preview = self.call("preview", self.call(), operations=[self.replace()])
        self.assertFalse(any("желательная" in w for w in preview["warnings"]))

    def test_required_duty_accepts_team_account_after_namesake_changes_key(self):
        self.r.set_task_dependency(ADMIN, "sound", OTHER, [ROLE], mode="required")
        self.slots = {ONE: {ROLE: ["A"], OTHER: []}}
        self.draft()
        self.call("save", self.call())
        self.r.add_service_task(ADMIN, "sound", "резерв")
        with self.r._connection() as db:
            self.r._write_contact(db, ADMIN, "sound", "резерв", "A", 515, "")
        plan = self.stored()
        summary = schedule_plan.plan_summary(self.r, plan, None)
        self.assertEqual(schedule_plan.candidates(plan, summary, ONE, OTHER), (["A · 111"], [], []))
        plan["slots"][ONE][OTHER] = ["A · 111"]
        updated = self.r.set_schedule_slots(ADMIN, "sound", MONTH, plan["slots"], validate_new_people=True)
        self.assertEqual([o["telegram_id"] for o in updated["editor_owners"]], [111, 111])

    def test_draft_owners_follow_roster_removal_and_task_rename(self):
        self.call("save", self.call())
        self.r.remove_service_member(ADMIN, "sound", "D")
        self.assertFalse(any(o["key"] == "D" for o in self.stored()["editor_owners"]))
        renamed = self.r.rename_plan_task("sound", MONTH, ROLE, "Монтаж")
        self.assertEqual({(o["task"], o["key"], o["telegram_id"]) for o in renamed["editor_owners"]},
                         {("Монтаж", "A", 111), ("Монтаж", "B", 112)})

    def test_team_removal_respects_approved_owner_before_and_after_copying_a_legacy_draft(self):
        from bot.identity_rehearsal import prepare_test_catalog
        from bot.team_changes import editable_card, save_card, StaleCard

        saved = self.call("save", self.call(), operations=[self.replace("D")])
        self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        self.assertEqual(self.stored()["approved_one_off"][0]["telegram_id"], 114)
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[ROLE, OTHER])
        prepare_test_catalog(self.r)

        def section():
            with self.r._connection() as db:
                db.execute("BEGIN")
                key, = db.execute(
                    "SELECT membership_id FROM memberships WHERE service_id='sound' AND local_name='D' "
                    "AND state='active'"
                ).fetchone()
                card = editable_card(self.r, db, ADMIN, "sound", key, MONTH)
                return card["memberships"][0]

        for draft in (False, True):
            with self.subTest(draft=draft):
                if draft:
                    with self.r._connection() as db:
                        db.execute("UPDATE schedule_plans SET editor_draft=1 WHERE service_id='sound'")
                    self.assertNotEqual(self.call()["slots"][ONE][ROLE], ["D"])
                before = self.stored()
                member = section()
                self.assertIsNotNone(member["revision"])
                self.assertFalse(member["can_exclude"])
                self.assertIsNone(member["draft_sundays"])
                for fields in ({"exclude": True}, {"issue_ids": []}):
                    change = {"membership_id": member["membership_id"], "revision": member["revision"],
                              "fields": fields}
                    with self.assertRaises(StaleCard):
                        save_card(self.r, ADMIN, "sound", member["membership_id"], MONTH, [change])
                self.assertEqual(self.stored(), before)

        # A later explicit assignment to the new account supersedes the older approval.
        with self.r._connection() as db:
            people = self.r.readiness_people("sound", connection=db)
            self.r.save_editor_draft(db, self.stored(), people, edited=True)
        self.assertTrue(section()["can_exclude"])

    def test_legacy_draft_rechecks_retained_approved_one_off(self):
        saved = self.call("save", self.call(), operations=[self.replace("D")])
        self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        self.call("create", self.call())
        with self.r._connection() as db:
            db.execute("UPDATE schedule_plans SET editor_owners_json=NULL WHERE service_id='sound'")
        self.r.bind_service_member(ADMIN, "sound", "D", 515, tasks=[ROLE, OTHER])
        loaded = self.call()
        self.assertNotEqual(loaded["slots"][ONE][ROLE], ["D"])
        previous = loaded["slots"][TWO][OTHER]
        self.assertNotEqual(previous, ["D"])
        slots = self.stored()["slots"]
        slots[TWO][ROLE] = ["C"]
        self.r.set_schedule_slots(ADMIN, "sound", MONTH, slots, validate_new_people=True)
        loaded = self.call()
        self.assertNotEqual(loaded["slots"][ONE][ROLE], ["D"])
        self.assertEqual(loaded["slots"][TWO][OTHER], previous)
        with self.assertRaisesRegex(ValueError, "нет в составе"):
            self.call("approve", loaded, acknowledged_warnings=loaded["warnings"])

    def test_saved_draft_keeps_dates_and_account_across_roster_key_changes(self):
        self.slots[ONE][ROLE] = ["D"]
        self.draft(days={ONE: {"D": -1, task_day_key("D", ROLE): -3}})
        self.call("save", self.call())
        with self.r._connection() as db:
            self.r._write_contact(db, ADMIN, "sound", ROLE, "D", 515, "")
        key = "D · 114"
        loaded = self.call()
        self.assertEqual(loaded["slots"][ONE], {ROLE: [key], OTHER: [key]})
        self.assertEqual(loaded["days"][ONE], {ROLE: "31.12", OTHER: "02.01"})
        before = self.stored()
        with patch.object(schedule_plan, "publication_text", wraps=schedule_plan.publication_text) as render:
            self.call("view_preview", loaded, view=self.call("settings", loaded)["view"])
            shown = render.call_args.args[1]
        self.assertEqual(shown["slots"][ONE], loaded["slots"][ONE])
        self.assertEqual(shown["days"][ONE], {key: -1, task_day_key(key, ROLE): -3})
        self.assertEqual(self.stored(), before)
        self.call("save", loaded)
        self.assertEqual(self.stored()["days"][ONE], {key: -1, task_day_key(key, ROLE): -3})
        self.r.set_responsible_contact(ADMIN, "sound", ROLE, "Other", 515)
        fresh = self.call()
        self.assertEqual(fresh["slots"][ONE], {ROLE: ["D"], OTHER: ["D"]})
        final = self.r.approve_schedule_without_publication(
            ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(self.stored()),
            expected_editor_version=fresh["version"], editor_warnings=fresh["warnings"],
        )
        self.assertEqual(final["approved"][ONE], fresh["slots"][ONE])
        self.assertEqual(final["approved_days"][ONE], {"D": -1, task_day_key("D", ROLE): -3})
        self.assertEqual(final["approved_one_off"][0]["telegram_id"], 114)

    def test_warning_card_names_use_exact_keys_even_when_one_id_is_a_prefix(self):
        with self.r._connection() as db:
            self.r._write_contact(db, ADMIN, "sound", OTHER, "A", 1112, "")
        self.r.add_service_task(ADMIN, "sound", "Дежурный")
        self.r.set_task_dependency(ADMIN, "sound", "Дежурный", [ROLE, OTHER], mode="required")
        self.slots[ONE][ROLE] = ["A · 1112"]
        self.slots[ONE]["Дежурный"] = ["A · 1112"]
        self.draft()
        loaded = self.call()
        labels = {p["key"]: p["name"] for p in loaded["people"]}
        self.assertEqual((labels["A · 111"], labels["A · 1112"]), ("A · №1", "A · №2"))
        self.assertCountEqual([w for w in loaded["warnings"] if "нет допуска" in w], [
            f"{ONE} · {task}: у «A · №2» нет допуска к задаче." for task in (ROLE, "Дежурный")
        ])
        self.call("approve", loaded, acknowledged_warnings=loaded["warnings"])
        self.assertEqual(self.stored()["approved_exceptions"][0]["telegram_id"], 1112)

    def test_duplicate_assignment_still_blocks_even_after_acknowledgment(self):
        self.slots[ONE][ROLE].append("A")
        self.draft()
        state = self.call()
        with self.assertRaisesRegex(ValueError, "дважды"):
            self.call("approve", state, acknowledged_warnings=state["warnings"])

    def test_member_without_qualifications_still_needs_monthly_limit_confirmation(self):
        self.r.set_service_member_tasks(ADMIN, "sound", "C", [])
        self.r.set_service_member_limit(ADMIN, "sound", "C", (1, 1))
        load = self.call()
        self.assertFalse(any("«C»" in text for text in load["warnings"]))
        operations = [self.replace("C"), dict(self.replace("C"), day=TWO, person="B")]
        preview = self.call("preview", load, operations=operations)
        limit = "У «C» назначений за месяц вне лимита — 2."
        self.assertIn(limit, preview["warnings"])
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", load, operations=operations,
                      acknowledged_warnings=[text for text in preview["warnings"] if text != limit])
        self.assertIsNone(self.stored()["approved"])

    def test_revoke_and_competing_writers(self):
        self.r.add_service_admin(ADMIN, "sound", 888)
        load = self.call(actor=888)
        self.r.remove_service_admin(ADMIN, "sound", 888)
        with self.assertRaises(PermissionError):
            self.call("save", load, actor=888, operations=[self.replace()])
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(self.call, "save", load, operations=[self.replace(name)]) for name in ("B", "C")]
        self.assertCountEqual([type(future.exception()) for future in writes], [type(None), EditorConflict])

    def test_poll_answers_use_actual_day_and_change_invalidates_version(self):
        self.r.set_service_member_day(ADMIN, "sound", "A", -1)
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO], poll_id="poll")
        self.r.record_readiness_answer("poll", 111, "", "A", [ONE])
        self.r.close_readiness_run(run["id"])
        self.draft(run_id=run["id"])
        load = self.call()
        self.assertEqual(load["source"], "poll")
        self.assertEqual(load["days"][ONE][ROLE], "02.01")
        self.assertEqual(next(p for p in self.call()["people"] if p["name"] == "A")["answers"][ONE], "Может")
        old = self.call()
        self.r.set_service_member_day(ADMIN, "sound", "A", 0)
        with self.assertRaises(EditorConflict):
            self.call("approve", old, acknowledged_warnings=old["warnings"])

    def test_picker_uses_poll_answer_for_selected_task_even_without_qualification(self):
        options = [{"date": ONE, "task": task, "weeks": [ONE]} for task in (ROLE, OTHER)]
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO],
                                          options=options, poll_id="tasks")
        self.r.record_readiness_answer("tasks", 114, "", "D", [option_key(ONE, OTHER)])
        self.r.close_readiness_run(run["id"])
        self.draft(run_id=run["id"])
        load = self.call()
        person = next(p for p in load["people"] if p["key"] == "D")
        self.assertEqual(person["tasks"], [OTHER])
        self.assertEqual(person["answers_by_task"][ONE][OTHER], "Может")
        self.assertEqual(person["answers_by_task"][ONE][ROLE], "Не может")
        preview = self.call("preview", load, operations=[self.replace("D")])
        self.assertIn(f"{ONE} · {ROLE}: «D» — не может.", preview["warnings"])

    def test_only_editor_uses_reverse_poll_answers_of_members_without_tasks(self):
        self.r.set_service_member_tasks(ADMIN, "sound", "C", [])
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO],
                                          reverse_poll=True, poll_id="no-tasks")
        self.r.record_readiness_answer("no-tasks", 113, "", "C", [ONE])
        self.r.close_readiness_run(run["id"])
        self.draft(run_id=run["id"])
        for with_plan in (False, True):
            ordinary = readiness.summarize(self.r, run, with_plan=with_plan)
            self.assertNotIn("C", ordinary.answered)
            self.assertEqual([answer["telegram_id"] for answer in ordinary.outside], [113])
        load = self.call()
        person = next(p for p in load["people"] if p["key"] == "C")
        self.assertEqual(person["tasks"], [])
        self.assertEqual(person["answers_by_task"][ONE][ROLE], "Не может")
        self.assertEqual(person["answers_by_task"][TWO][ROLE], "Может")
        preview = self.call("preview", load, operations=[self.replace("C")])
        self.assertIn(f"{ONE} · {ROLE}: «C» — не может.", preview["warnings"])

    def test_create_from_effective_replacements_then_approval_preserves_post_and_no_delivery(self):
        self.r.redeem_max_link_code(self.r.issue_max_link_code(ADMIN, "sound"), -901, "Команда")
        initial = self.publish()
        load = self.call()
        self.r.set_replacement("sound", ONE, ROLE, "A", "C", 113, "", "admin", ADMIN)
        with self.assertRaises(EditorConflict):
            self.call("create", load)
        approved = self.call()
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["slots"][ONE][ROLE], ["C"])
        self.assertEqual(approved["publication"]["telegram"], "Действующая версия")
        with self.assertRaisesRegex(ValueError, "создайте"):
            self.call("save", approved, operations=[self.replace()])
        draft = self.call("create", approved)
        self.assertEqual(draft["slots"], approved["slots"])
        self.assertEqual(self.stored()["approved"], self.slots)
        self.assertEqual(draft["changes"], [])
        before = self.r.pending_max_messages()
        with patch.object(self.r, "_record_max_schedule", side_effect=AssertionError):
            result = self.call("approve", draft)
        self.assertEqual(self.r.pending_max_messages(), before)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["publication"]["telegram"], "Предыдущая версия")
        current = self.stored()
        self.assertEqual(current["message_ids"], [12, 13])
        self.assertEqual(current["telegram_approved_at"], initial["approved_at"])
        self.assertEqual(current["baseline"]["last_telegram"]["slots"], self.slots)
        self.assertEqual(current["approved"][ONE][ROLE], ["C"])
        self.assertEqual(result["version"], self.call()["version"])
        with self.assertRaises(EditorConflict):
            self.call("approve", draft)

    def test_omitted_draft_date_rejects_replacement_from_approved_schedule(self):
        self.publish()
        self.slots[ONE][ROLE] = []
        tasks = schedule_plan.plan_tasks(self.r, "sound")
        next(task for task in tasks if task["name"] == ROLE)["skip_dates"] = [ONE]
        self.draft(tasks=tasks)
        self.r.set_replacement("sound", ONE, ROLE, "A", "C", 113, "", "admin", ADMIN)
        draft = self.call()
        self.assertEqual(draft["transfers"], [])
        with self.assertRaises(ValueError):
            self.call("save", draft, operations=[{"op": "transfer", "day": ONE}])
        self.assertEqual(self.stored()["slots"][ONE][ROLE], [])
        self.assertEqual(self.stored()["approved"][ONE][ROLE], ["A"])

    def test_transfer_distinguishes_same_person_on_two_dates(self):
        self.publish()
        draft = self.call("create", self.call())
        self.call("save", draft, operations=[self.replace("C")])
        self.r.set_schedule_day(ADMIN, "sound", MONTH, ONE, "C", -1, task=ROLE)
        self.r.set_replacement("sound", ONE, ROLE, "A", "C", 113, "", "admin", ADMIN)
        conflict, = self.call()["transfers"]
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["current"], conflict["proposed"])
        self.assertEqual(conflict["current_dates"], {"C": "2027-01-02"})
        self.assertEqual(conflict["proposed_dates"], {"C": ONE})

    def test_transfer_one_day_and_month_require_per_task_choices(self):
        self.publish()
        draft = self.call("create", self.call())
        self.call("save", draft, operations=[self.replace("B")])
        for day, old in ((ONE, "A"), (TWO, "B")):
            self.r.set_replacement("sound", day, ROLE, old, "C", 113, "", "admin", ADMIN)
        load = self.call()
        self.assertEqual(len(load["transfers"]), 2)
        conflict, plain = load["transfers"]
        self.assertTrue(conflict["conflict"])
        self.assertFalse(plain["conflict"])
        self.assertEqual(conflict["original"], ["A"])
        with self.assertRaisesRegex(ValueError, "расхождения"):
            self.call("save", load, operations=[{"op": "transfer"}])
        one = self.call("preview", load, operations=[{"op": "transfer", "day": TWO}])
        self.assertEqual(one["slots"][ONE][ROLE], ["B"])
        self.assertEqual(one["slots"][TWO][ROLE], ["C"])
        for choice, name in (("keep", "B"), ("replace", "C")):
            op = {"op": "transfer", "choices": {conflict["id"]: choice}}
            result = self.call("preview", load, operations=[op])
            self.assertEqual(result["slots"][ONE][ROLE], [name])
            self.assertEqual(result["slots"][TWO][ROLE], ["C"])
            self.assertEqual(result["slots"][ONE][OTHER], ["D"])

    def test_template_is_per_service_and_does_not_save_preview(self):
        stored = self.stored()
        load = self.call()
        with self.assertRaises(ValueError):
            self.call("template", load, template="{unknown}")
        result = self.call("template", load, template="  Привет {month}  ", operations=[self.replace()])
        self.assertEqual(result["template"], "Привет {month}")
        self.assertEqual(result["slots"][ONE][ROLE], ["C"])
        self.assertEqual(result["version"], self.call()["version"])
        self.assertEqual(self.stored(), stored)
        with self.assertRaises(EditorConflict):
            self.call("save", load, operations=[self.replace()])
        self.r.set_readiness_settings(ADMIN, "sound", month_min=1)
        self.assertEqual(self.r.get_readiness_settings("sound")["plan_common_template"], "Привет {month}")
        self.assertEqual(self.r.get_readiness_settings("kitchen")["plan_common_template"], "")

    def test_peer_approval_invalidates_confirmation_and_new_warning_must_be_acknowledged(self):
        self.r.set_service_enabled(ADMIN, "kitchen", True)
        self.r.bind_service_member(ADMIN, "kitchen", "Peer", 222, tasks=["старший"])
        self.r.set_member_together(ADMIN, "sound", "A", "kitchen", "Peer")
        old = self.call()
        slots = {TWO: {"старший": ["Peer"]}}
        self.r.save_schedule_draft("kitchen", MONTH, run_id=None, dates=[TWO], tasks=[{"name": "старший"}],
                                   slots=slots, last_served={})
        self.r.approve_schedule_plan(ADMIN, "kitchen", MONTH, slots, chat_id=None, message_id=None)
        with self.assertRaises(EditorConflict):
            self.call("approve", old, acknowledged_warnings=old["warnings"])
        fresh = self.call()
        self.assertTrue(any("Peer" in text for text in fresh["warnings"]))
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", fresh)
        self.call("approve", fresh, acknowledged_warnings=fresh["warnings"])

    def test_registry_checks_replacement_revision_and_late_max_receipt_uses_queued_version(self):
        self.r.redeem_max_link_code(self.r.issue_max_link_code(ADMIN, "sound"), -901, "Команда")
        approved = self.publish()
        version = self.r.schedule_replacement_version("sound")
        self.r.set_replacement("sound", ONE, ROLE, "A", "C", 113, "", "admin", ADMIN)
        with self.assertRaises(StaleDraftRefresh):
            self.r.approve_schedule_without_publication(
                ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(self.stored()),
                expected_replacements=version,
            )
        with self.r._connection() as db:
            message = self.r._record_max_schedule(
                db, "sound", MONTH, MaxSchedulePublication(-901, "v1", None, {}, parts=["one", "two"]),
            )
        self.assertEqual(self.call()["publication"]["max"], "В очереди")
        self.r.advance_max_message(message)
        self.assertIsNone(self.stored()["max_approved_at"])
        draft = self.call("create", self.call())
        self.call("approve", draft)
        self.r.advance_max_message(message)
        self.assertEqual(self.stored()["max_approved_at"], approved["approved_at"])
        self.assertEqual(self.call()["publication"]["max"], "Предыдущая версия")

    def test_change_only_personal_day_displays_original_and_proposed_dates(self):
        self.publish()
        self.r.set_schedule_day(ADMIN, "sound", MONTH, ONE, "A", -1, task=ROLE)
        result = self.call()
        self.assertEqual(result["approved_days"][ONE][ROLE], "03.01")
        self.assertEqual(result["approved_person_periods"][ONE][ROLE], {"A": "03.01"})
        self.assertEqual(result["person_periods"][ONE][ROLE], {"A": "02.01"})
        self.assertEqual(result["changes"], [{
            "day": ONE, "task": ROLE, "before": ["A"], "after": ["A"],
            "before_period": "03.01", "after_period": "02.01",
        }])
        approved = self.call("approve", result)
        self.assertEqual(approved["changes"], [])
        self.assertEqual(approved["approved_days"][ONE][ROLE], "02.01")
        self.assertEqual(approved["person_periods"][ONE][ROLE], {"A": "02.01"})
        self.r.set_service_member_day(ADMIN, "sound", "B", 2)
        changed = self.call()
        self.assertEqual(changed["approved_days"][TWO][ROLE], "10.01")
        self.assertEqual(changed["days"][TWO][ROLE], "12.01")
        self.assertEqual(changed["person_periods"][TWO][ROLE], {"B": "12.01"})

    def test_disabled_and_archived_services_are_closed_before_writes(self):
        load = self.call()
        self.r.set_service_enabled(ADMIN, "sound", False)
        with self.assertRaises(PermissionError):
            self.call("save", load, operations=[self.replace()])
        self.r.set_service_enabled(ADMIN, "sound", True)
        with self.r._connection() as db:
            db.execute("UPDATE services SET archived=1 WHERE id='sound'")
        with self.assertRaises((ValueError, PermissionError)):
            self.call("approve", load)
        self.assertIsNone(self.stored()["approved"])

    def test_telegram_cannot_bypass_web_errors_warnings_or_roster_version(self):
        self.slots[ONE][OTHER] = ["C"]
        self.draft()
        blocked = self.call("save", self.call(), operations=[self.replace()])

        def telegram(state, **kwargs):
            return self.r.approve_schedule_without_publication(
                ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(self.stored()),
                expected_editor_version=state["version"], **kwargs,
            )
        self.assertTrue(any("занят" in w for w in blocked["warnings"]))
        with self.assertRaises(StaleDraftRefresh):
            telegram(blocked)
        cleared = self.call("save", blocked, operations=[dict(op="remove", day=ONE, task=ROLE, person="C")])
        self.assertTrue(cleared["warnings"])
        with self.assertRaises(StaleDraftRefresh):
            telegram(cleared)
        self.r.bind_service_member(ADMIN, "sound", "E", 222, tasks=[ROLE])
        with self.assertRaises(StaleDraftRefresh):
            telegram(cleared, editor_warnings=cleared["warnings"])
        self.assertIsNone(self.stored()["approved"])
        fresh = self.call()
        self.assertIsNotNone(telegram(fresh, editor_warnings=fresh["warnings"])["approved"])

    def test_strict_role_cannot_be_overfilled_but_link_can_be_acknowledged(self):
        self.r.add_service_task(ADMIN, "sound", "Дежурный")
        for i, name in enumerate("AC"):
            self.r.set_responsible_contact(ADMIN, "sound", "Дежурный", name, 111 + 2 * i)
        self.r.set_task_dependency(ADMIN, "sound", "Дежурный", [ROLE, OTHER], mode="required")
        self.slots[ONE]["Дежурный"] = ["A"]
        self.slots[TWO]["Дежурный"] = []
        self.draft()
        load = self.call()
        self.assertTrue(next(t["strict_max"] for t in load["tasks"] if t["name"] == "Дежурный"))
        with self.assertRaisesRegex(ValueError, "ровно один"):
            self.call("save", load, operations=[{
                "op": "add", "day": ONE, "task": "Дежурный", "new_person": "C", "over_limit": True,
            }])
        saved = self.call("save", load, operations=[dict(self.replace(), task="Дежурный")])
        self.assertFalse(saved["errors"])
        self.assertTrue(any("не входит" in text for text in saved["warnings"]))
        with self.assertRaisesRegex(ValueError, "предупреждения"):
            self.call("approve", saved)
        final = self.call("approve", saved, acknowledged_warnings=saved["warnings"])
        self.assertEqual(final["approved"][ONE]["Дежурный"], ["C"])
        self.assertFalse(any("не входит" in w for w in self.stored()["approval_warnings"]))

    def test_reverse_poll_overlapping_windows_respects_explicit_exclusion(self):
        options = [
            {"date": ONE, "task": ROLE, "weeks": [ONE], "window": [0, 6]},
            {"date": TWO, "task": ROLE, "weeks": [TWO], "window": [-1, 0]},
        ]
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO],
                                          options=options, reverse_poll=True, poll_id="reverse")
        self.draft(run_id=run["id"], days={TWO: {task_day_key("B", ROLE): -1}})
        self.r.record_readiness_answer("reverse", 112, "", "B", [option_key(ONE, ROLE)])
        self.r.close_readiness_run(run["id"])
        result = self.call()
        self.assertTrue(any(item["day"] == TWO and item["task"] == ROLE and "не может" in item["text"]
                            for item in result["issues"]))

    def test_reverse_poll_exclusion_covers_shifted_day_without_qualification(self):
        self.r.set_service_member_day(ADMIN, "sound", "D", -1)
        options = [
            {"date": ONE, "task": ROLE, "weeks": [ONE], "window": [0, 6], "date_only": True},
            {"date": TWO, "task": ROLE, "weeks": [TWO], "window": [-1, 0], "date_only": True},
        ]
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO],
                                          options=options, reverse_poll=True, poll_id="overlap")
        self.r.record_readiness_answer("overlap", 114, "", "D", [ONE])
        self.r.close_readiness_run(run["id"])
        self.draft(run_id=run["id"])
        load = self.call()
        person = next(p for p in load["people"] if p["key"] == "D")
        self.assertEqual(person["tasks"], [OTHER])
        self.assertEqual(person["answers_by_task"][TWO][ROLE], "Не может")
        op = dict(self.replace("D"), day=TWO, person="B")
        preview = self.call("preview", load, operations=[op])
        self.assertEqual(preview["days"][TWO][ROLE], "09.01")
        self.assertIn(f"{TWO} · {ROLE}: «D» — не может.", preview["warnings"])

    def test_excel_preserves_legacy_baseline_and_actual_source(self):
        self.publish()
        original = self.stored()
        for key in ("B", "C"):
            slots = {**self.slots, ONE: {ROLE: [key], OTHER: ["D"]}}
            self.r.import_excel_plan(ADMIN, "sound", MONTH, dates=list(slots), tasks=original["tasks"],
                                     slots=slots, days={})
            self.assertEqual(self.stored()["baseline"]["last_telegram"]["slots"], self.slots)
            self.assertEqual(self.call()["source"], "excel")
            self.assertEqual(self.call()["status"], "approved")

    def test_approval_and_poll_close_are_atomic_and_require_an_explicit_choice(self):
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO], poll_id="early",
                                          deadline="2026-12-30T16:30:00+00:00")
        self.draft(run_id=run["id"])
        self.r.record_readiness_answer("early", 111, "", "A", [ONE])
        initial = self.call()
        self.assertTrue(initial["poll_open"])
        self.assertEqual((initial["poll_answered"], initial["poll_total"], initial["poll_deadline"]),
                         (1, 4, "30.12 19:30"))
        for choice in ({}, {"stop_poll": 1}, {"stop_poll": "false"}, {"stop_poll": None}):
            with self.subTest(choice=choice), self.assertRaisesRegex(ValueError, "опрос"):
                self.call("approve", initial, acknowledged_warnings=initial["warnings"], **choice)
        with self.assertRaisesRegex(ValueError, "опрос"):
            self.call("save", initial, stop_poll=True)
        self.r.record_readiness_answer("early", 112, "", "B", [TWO])
        with self.assertRaises(EditorConflict):
            self.call("approve", initial, acknowledged_warnings=initial["warnings"], stop_poll=True)
        save = self.call("save", self.call(), operations=[self.replace()])
        self.assertTrue(save["poll_open"])
        with patch.object(self.r, "close_readiness_run", return_value=False), self.assertRaises(EditorConflict):
            self.call("approve", save, acknowledged_warnings=save["warnings"], stop_poll=True)
        self.assertIsNone(self.stored()["approved"])
        self.assertEqual(self.r.get_readiness_run_by_id(run["id"])["status"], "open")
        approved = self.call("approve", save, acknowledged_warnings=save["warnings"], stop_poll=True)
        self.assertFalse(approved["poll_open"])
        self.assertEqual(self.stored()["approved"][ONE][ROLE], ["C"])
        self.assertFalse(self.r.record_readiness_answer("early", 112, "", "B", [ONE]))
        self.assertEqual(len(self.r.list_readiness_answers(run["id"])), 2)
        self.assertEqual(approved["version"], self.call()["version"])

    def test_leave_poll_open_accepts_more_answers_and_later_close_preserves_approval(self):
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO], poll_id="more")
        self.draft(run_id=run["id"])
        saved = self.call("save", self.call(), operations=[self.replace()])
        approved = self.call("approve", saved, acknowledged_warnings=saved["warnings"], stop_poll=False)
        self.assertTrue(approved["poll_open"])
        self.assertTrue(self.r.record_readiness_answer("more", 113, "", "C", [TWO]))
        before = self.stored()
        self.assertEqual(before["approved"][ONE][ROLE], ["C"])
        bot = AsyncMock()
        with patch("bot.schedule_plan.ensure_plan") as build:
            asyncio.run(readiness.close_run(bot, self.r, run, self.r.get_service("sound"), timezone.utc,
                                            ADMIN, logging.getLogger(__name__), 4096))
            build.assert_not_called()
        self.assertEqual(self.stored(), before)
        self.assertEqual(self.r.list_unfinished_readiness_runs(), [])
        self.assertFalse(self.call()["poll_open"])

    def test_closing_open_poll_preserves_independent_excel_approval_and_manual_edits(self):
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO], poll_id="excel")
        self.r.import_excel_plan(ADMIN, "sound", MONTH, dates=list(self.slots), tasks=self.stored()["tasks"],
                                 slots=self.slots, days={})
        draft = self.call("create", self.call())
        saved = self.call("save", draft, operations=[self.replace()])
        self.call("approve", saved, acknowledged_warnings=saved["warnings"], stop_poll=False)
        before = self.stored()
        self.assertEqual(before["approved"][ONE][ROLE], ["C"])
        with patch("bot.schedule_plan.ensure_plan") as build:
            asyncio.run(readiness.close_run(AsyncMock(), self.r, run, self.r.get_service("sound"), timezone.utc,
                                            ADMIN, logging.getLogger(__name__), 4096))
            build.assert_not_called()
        self.assertEqual(self.stored(), before)

    def test_new_poll_hides_old_autoplan_but_its_own_draft_and_excel_are_available(self):
        self.publish()
        prior = self.call()
        self.r.cancel_schedule_approval("sound", MONTH)
        run = self.r.create_readiness_run("sound", MONTH, status="open", dates=[ONE, TWO], poll_id="new")
        for state in (prior, self.call()):
            with self.assertRaises(EditorConflict):
                self.call("approve", state)
        self.assertEqual(self.call()["status"], "empty")
        self.assertIsNone(self.stored()["approved"])
        self.draft(run_id=run["id"])
        self.assertEqual(self.call()["status"], "draft")
        slots, tasks = self.slots, self.stored()["tasks"]
        self.r.import_excel_plan(ADMIN, "sound", MONTH, dates=list(slots), tasks=tasks, slots=slots, days={})
        load = self.call()
        self.assertEqual((load["status"], load["source"]), ("approved", "excel"))
        created = self.call("create", load)
        self.r.record_readiness_answer("new", 111, "", "A", [ONE])
        with self.assertRaises(EditorConflict):
            self.call("save", created, operations=[self.replace()])
        self.r.close_readiness_run(run["id"])
        self.draft(run_id=run["id"])
        with self.r._connection() as db:
            db.execute("UPDATE schedule_plans SET run_id=NULL WHERE service_id='sound'")
        locked = self.call()
        self.assertEqual(locked["status"], "approved")
        self.assertTrue(locked["read_only"])
        with self.assertRaises(EditorConflict):
            self.call("create", locked)
        with patch("bot.schedule_plan.plan_png", return_value=b"png") as render:
            self.call("picture", locked)
            self.assertFalse(render.call_args.kwargs["working"])
        with self.assertRaises(StaleDraftRefresh):
            self.r.approve_schedule_without_publication(
                ADMIN, "sound", MONTH, expected_version=self.r.schedule_plan_version(self.stored()),
            )

    def test_load_and_monthly_limit_count_actual_days_not_sunday_blocks(self):
        self.r.set_service_member_week_tasks(ADMIN, "sound", "A", [ROLE, OTHER])
        self.r.set_service_member_limit(ADMIN, "sound", "A", (0, 1))
        self.slots[ONE][OTHER] = ["A"]
        self.draft()
        before = self.call()
        self.assertEqual(next(card["load"] for card in before["people"] if card["name"] == "A"), 1)
        self.r.set_schedule_day(ADMIN, "sound", MONTH, ONE, "A", -1, task=OTHER)
        after = self.call()
        self.assertEqual(next(card["load"] for card in after["people"] if card["name"] == "A"), 2)
        self.assertTrue(any("«A»" in text and "лимита" in text for text in after["warnings"]))

    def test_legacy_max_delivery_and_identical_payload_republication(self):
        self.r.redeem_max_link_code(self.r.issue_max_link_code(ADMIN, "sound"), -901, "Команда")
        initial = self.publish()
        with self.r._connection() as db:
            signature, assignments, _ = self.r._max_replacement_snapshot(db, "sound", MONTH)
            message = self.r._record_max_schedule(
                db, "sound", MONTH, MaxSchedulePublication(-901, signature, None, assignments, parts=["part"]),
            )
        self.r.advance_max_message(message)
        with self.r._connection() as db:
            db.execute("UPDATE max_messages SET schedule_approved_at=NULL WHERE id=?", (message,))
            db.execute("UPDATE schedule_plans SET max_approved_at=NULL WHERE service_id='sound'")
        self.assertEqual(self.call()["publication"]["max"], "Действующая версия")
        new = self.call("approve", self.call("create", self.call()))
        self.assertEqual(new["status"], "approved")
        with self.r._connection() as db:
            self.r._record_max_schedule(
                db, "sound", MONTH, MaxSchedulePublication(-901, signature, signature, assignments),
            )
        self.assertNotEqual(self.stored()["approved_at"], initial["approved_at"])
        self.assertEqual(self.stored()["max_approved_at"], self.stored()["approved_at"])
        with self.r._connection() as db:
            stamp = db.execute("SELECT schedule_approved_at FROM max_messages WHERE id=?", (message,)).fetchone()[0]
        self.assertEqual(stamp, self.stored()["approved_at"])

    def test_external_substitute_is_visible_but_cannot_be_silently_transferred(self):
        self.publish()
        self.r.set_replacement("sound", ONE, ROLE, "A", "Гость", None, "", "admin", ADMIN)
        result = self.call()
        self.assertEqual(result["slots"][ONE][ROLE], ["Гость"])
        self.assertEqual(next(p["tasks"] for p in result["people"] if p["name"] == "Гость"), [])
        with self.assertRaisesRegex(ValueError, "состав"):
            self.call("create", result)
        self.assertEqual(self.stored()["approved"], self.slots)

    def test_returning_to_previous_max_chat_uses_that_chats_successful_version(self):
        def bind(chat):
            self.r.redeem_max_link_code(self.r.issue_max_link_code(ADMIN, "sound"), chat, "Команда")
            pending = self.r.pending_max_link(ADMIN, "sound")
            if pending:
                self.r.confirm_max_link(ADMIN, "sound", pending["digest"][:12])
            self.assertEqual(self.r.get_service("sound")["max_chat_id"], chat)

        def deliver(chat, signature):
            with self.r._connection() as db:
                message = self.r._record_max_schedule(
                    db, "sound", MONTH, MaxSchedulePublication(chat, signature, None, {}, parts=["part"]),
                )
            self.assertIsNotNone(message)
            self.r.advance_max_message(message)

        bind(-901)
        self.publish()
        deliver(-901, "old")
        bind(-902)
        draft = self.call("create", self.call())
        self.call("approve", draft, operations=[self.replace()])
        deliver(-902, "new")
        self.assertEqual(self.call()["publication"]["max"], "Действующая версия")
        bind(-901)
        self.assertEqual(self.call()["publication"]["max"], "Предыдущая версия")
        bind(-902)
        self.assertEqual(self.call()["publication"]["max"], "Действующая версия")

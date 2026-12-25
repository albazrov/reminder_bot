"""Transfer saved replacements to a draft without touching the publication."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bot import schedule_plan
from bot.service_registry import ServiceRegistry, StaleDraftRefresh
from bot.services import task_day_key


ADMIN, EDITOR = 1001, 2001
SERVICE, TASK, OTHER = "sound", "звук", "сборка"
MONTH, FIRST, SECOND = "2099-01", "2099-01-04", "2099-01-11"
IDS = {"A": 501, "B": 502, "C": 503, "D": 504}


class DraftTransferRegistryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.registry.initialize(ADMIN, -10001)
        self.registry.add_service_admin(ADMIN, SERVICE, EDITOR)
        self.registry.set_group_chat(ADMIN, SERVICE, -10002, enabled=True)
        for name, account in IDS.items():
            self.registry.bind_service_member(ADMIN, SERVICE, name, account, tasks=[TASK, OTHER])

    def approve(self, slots, days=None):
        self.registry.save_schedule_draft(
            SERVICE, MONTH, run_id=None, dates=list(slots), tasks=self.registry.plan_tasks(SERVICE),
            slots=slots, last_served={}, days=days,
        )
        self.registry.approve_schedule_plan(
            ADMIN, SERVICE, MONTH, slots, days=days, chat_id=-10002, message_id=42,
        )

    def replace(self, day=FIRST, task=TASK, old="A", new="B"):
        self.registry.set_replacement(
            SERVICE, day, task, old, new, IDS.get(new, 999), "", "admin", ADMIN,
            confirm_substitute=True, notices=[{"id": day + task + old, "service_id": SERVICE}],
        )

    def plan(self):
        return self.registry.get_schedule_plan(SERVICE, MONTH)

    def preview(self):
        plan = self.plan()
        return schedule_plan.revision(plan), schedule_plan.draft_replacement_options(self.registry, plan)

    def transfer(self, preview, choices=None):
        return self.registry.transfer_draft_replacements(
            EDITOR, SERVICE, MONTH, *preview, {} if choices is None else choices,
        )

    def test_transfer_one_period_preserves_other_replacements_and_rejects_wrong_scope(self):
        self.approve({FIRST: {TASK: ["A"]}, SECOND: {TASK: ["A"]}}, {FIRST: {"A": -4}})
        self.replace("2098-12-31")
        self.replace(SECOND)
        plan = self.plan()
        options = schedule_plan.draft_replacement_options(self.registry, plan, source_day=FIRST)
        self.assertEqual([o["day"] for o in options], [FIRST])
        args = (EDITOR, SERVICE, MONTH, schedule_plan.revision(plan), options, {})
        for wrong in (SECOND, "2099-01-18", None):
            with self.assertRaises(StaleDraftRefresh):
                self.registry.transfer_draft_replacements(*args, source_day=wrong)
        result = self.registry.transfer_draft_replacements(*args, source_day=FIRST)
        self.assertEqual(result["slots"][FIRST][TASK], ["B"])
        self.assertEqual(result["slots"][SECOND], plan["slots"][SECOND])
        self.assertEqual(result["approved"], plan["approved"])
        self.assertEqual([o["day"] for o in self.preview()[1]], [SECOND])

    def test_disabled_task_does_not_block_transfer_or_lose_its_saved_assignments(self):
        self.approve({FIRST: {TASK: ["A"], OTHER: ["C"]}}, {FIRST: {"C": -1}})
        self.replace()
        self.replace("2099-01-03", OTHER, "C", "D")
        previous = self.preview()
        self.assertEqual(len(previous[1]), 2)
        self.registry.set_service_task_enabled(ADMIN, SERVICE, OTHER, False)
        before = self.plan()
        with self.assertRaises(StaleDraftRefresh):
            self.transfer(previous)
        preview = self.preview()
        self.assertEqual([o["task"] for o in preview[1]], [TASK])
        self.assertEqual(schedule_plan.draft_replacement_options(
            self.registry, before, source_day=FIRST,
        ), preview[1])
        saved = self.registry.transfer_draft_replacements(
            EDITOR, SERVICE, MONTH, *preview, {}, source_day=FIRST,
        )
        self.assertEqual(saved["slots"][FIRST], {TASK: ["B"], OTHER: ["C"]})
        self.assertEqual(saved["days"], before["days"])
        self.assertEqual(saved["approved"], before["approved"])
        self.assertEqual(self.preview()[1], [])
        self.registry.set_service_task_enabled(ADMIN, SERVICE, OTHER, True)
        self.assertEqual([o["task"] for o in self.preview()[1]], [OTHER])

    def test_only_draft_changes_and_actual_dates_survive_including_sunday(self):
        self.registry.set_service_member_day(ADMIN, SERVICE, "B", 2)
        slots = {FIRST: {TASK: ["A"], OTHER: ["C"]}, SECOND: {TASK: ["A"]}}
        self.approve(slots, {FIRST: {task_day_key("A", TASK): -4, "C": -1}})
        self.replace("2098-12-31")
        self.replace(SECOND)
        before = self.plan()
        notices = self.registry.pending_replacement_notices()
        rows = self.registry.list_replacements(SERVICE, "2098-12-31", include_source=True)
        preview = self.preview()
        self.registry.on_change = Mock()
        with patch.object(self.registry, "_connect", wraps=self.registry._connect) as connections:
            saved = self.transfer(preview)
        connections.assert_called_once_with()
        self.registry.on_change.assert_called_once_with()
        self.assertEqual(saved, self.plan())
        self.assertTrue(saved["edited"])
        self.assertTrue(saved["dirty"])
        self.assertEqual(saved["slots"], {FIRST: {TASK: ["B"], OTHER: ["C"]}, SECOND: {TASK: ["B"]}})
        self.assertEqual(saved["days"], {
            FIRST: {task_day_key("B", TASK): -4, "C": -1}, SECOND: {task_day_key("B", TASK): 0},
        })
        for field in ("approved", "approved_at", "approved_days", "approved_tasks", "message_ids"):
            self.assertEqual(saved[field], before[field])
        self.assertEqual(self.registry.list_replacements(SERVICE, "2098-12-31", include_source=True), rows)
        self.assertEqual(self.registry.pending_replacement_notices(), notices)
        self.assertEqual(self.registry.get_confirmation(SERVICE, SECOND, TASK, IDS["B"]), "confirmed")
        self.assertEqual(self.preview()[1], [])
        with self.assertRaises(StaleDraftRefresh):
            self.transfer(preview)

    def test_conflicts_require_exact_choices_and_do_not_mix_assignments(self):
        self.approve({FIRST: {TASK: ["A", "C"]}, SECOND: {TASK: ["A"]}})
        self.replace()
        self.replace(SECOND)
        before = self.registry.set_schedule_slots(
            ADMIN, SERVICE, MONTH, {FIRST: {TASK: ["D"]}, SECOND: {TASK: []}},
        )
        preview = self.preview()
        self.registry.on_change = Mock()
        for choices in (
            {}, {0: True}, {0: 1, 1: True}, {False: True, 1: True}, {0: True, 1: False, 2: True},
        ):
            with self.subTest(choices=choices), self.assertRaises(ValueError):
                self.transfer(preview, choices)
        self.assertEqual(self.transfer(preview, {0: False, 1: False}), before)
        self.assertEqual(self.plan(), before)
        self.registry.on_change.assert_not_called()
        saved = self.transfer(preview, {0: True, 1: False})
        self.assertEqual(saved["slots"], {FIRST: {TASK: ["B", "C"]}, SECOND: {TASK: []}})
        self.assertEqual(saved["approved"], before["approved"])

    def test_conflict_can_correct_only_the_day_of_an_existing_substitute(self):
        self.approve({FIRST: {TASK: ["A"]}})
        self.replace()
        self.registry.set_schedule_slots(ADMIN, SERVICE, MONTH, {FIRST: {TASK: ["B"]}})
        before = self.registry.set_schedule_day(ADMIN, SERVICE, MONTH, FIRST, "B", 1, task=TASK)
        preview = self.preview()
        self.assertEqual(self.transfer(preview, {0: False}), before)
        saved = self.transfer(preview, {0: True})
        self.assertEqual(saved["slots"], before["slots"])
        self.assertEqual(saved["days"], {FIRST: {task_day_key("B", TASK): 0}})
        self.assertEqual(self.preview()[1], [])

    def test_rechecks_permissions_replacements_and_draft_in_write_transaction(self):
        self.approve({FIRST: {TASK: ["A"]}})
        self.replace()
        preview = self.preview()
        self.registry.remove_service_admin(ADMIN, SERVICE, EDITOR)
        with self.assertRaises(PermissionError):
            self.transfer(preview)
        self.registry.add_service_admin(ADMIN, SERVICE, EDITOR)
        self.replace(old="B", new="C")
        self.assertEqual(schedule_plan.revision(self.plan()), preview[0])
        with self.assertRaises(StaleDraftRefresh):
            self.transfer(preview)
        preview = self.preview()
        before = self.registry.set_schedule_slots(ADMIN, SERVICE, MONTH, {FIRST: {TASK: ["D"]}})
        with self.assertRaises(StaleDraftRefresh):
            self.transfer(preview)
        self.assertEqual(self.plan(), before)

    def test_one_unresolvable_replacement_blocks_every_change_even_when_skipped(self):
        self.approve({FIRST: {TASK: ["A"]}, SECOND: {TASK: ["A"]}})
        self.replace()
        self.replace(SECOND, new="Guest")
        before = self.registry.set_schedule_slots(
            ADMIN, SERVICE, MONTH, {FIRST: {TASK: ["A"]}, SECOND: {TASK: ["D"]}},
        )
        preview = self.preview()
        self.assertTrue(preview[1][1]["error"])
        with self.assertRaisesRegex(ValueError, "состав"):
            self.transfer(preview, {1: False})
        self.assertEqual(self.plan(), before)

    def test_busy_check_uses_final_decisions_for_all_tasks(self):
        self.approve({FIRST: {TASK: ["A"], OTHER: ["B"]}})
        self.replace()
        self.replace(task=OTHER, old="B", new="A")
        before = self.registry.set_schedule_slots(
            ADMIN, SERVICE, MONTH, {FIRST: {TASK: ["A"], OTHER: ["B", "C"]}},
        )
        preview = self.preview()
        with self.assertRaisesRegex(ValueError, "занят"):
            self.transfer(preview, {1: False})
        self.assertEqual(self.plan(), before)
        saved = self.transfer(preview, {1: True})
        self.assertEqual(saved["slots"][FIRST], {TASK: ["B"], OTHER: ["A"]})

    def test_new_required_link_cannot_be_broken_by_an_older_replacement(self):
        self.approve({FIRST: {TASK: ["A"], OTHER: ["A"]}})
        self.replace(task=OTHER)
        self.registry.set_task_dependency(ADMIN, SERVICE, OTHER, [TASK], mode="required")
        before = self.plan()
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.transfer(self.preview())
        self.assertEqual(self.plan(), before)

    def test_kitchen_duty_can_transfer_to_another_member_of_the_same_shift(self):
        service, head, team, duty = "kitchen", "старший", "в смене", "Скатерти"
        self.registry.add_service_admin(ADMIN, service, EDITOR)
        self.registry.set_service_task_enabled(ADMIN, service, "пироги", False)
        self.registry.add_service_task(ADMIN, service, duty)
        self.registry.set_task_dependency(ADMIN, service, duty, [head, team], mode="required")
        for key, tasks in (("A", [team, duty]), ("B", [team, duty]), ("C", [head])):
            self.registry.bind_service_member(ADMIN, service, key, IDS[key], tasks=tasks)
        dates = schedule_plan.free_run(service, 2099, 1)["dates"]
        slots = {day: {head: ["C"], team: ["A", "B"], duty: ["A"]} for day in dates}
        self.registry.import_excel_plan(
            ADMIN, service, MONTH, dates=dates, tasks=self.registry.plan_tasks(service),
            slots=slots, days={},
        )
        self.registry.set_replacement(
            service, FIRST, duty, "A", "B", IDS["B"], "", "admin", ADMIN, expect_current=True,
        )
        plan = self.registry.get_schedule_plan(service, MONTH)
        options = schedule_plan.draft_replacement_options(self.registry, plan)
        saved = self.registry.transfer_draft_replacements(
            EDITOR, service, MONTH, schedule_plan.revision(plan), options, {},
        )
        self.assertEqual(saved["slots"][FIRST], {head: ["C"], team: ["A", "B"], duty: ["B"]})
        self.assertEqual(saved["approved"], slots)

    def test_transfer_keeps_other_day_overrides_for_a_weekly_bundle(self):
        self.registry.set_service_member_week_tasks(ADMIN, SERVICE, "B", [TASK, OTHER])
        self.approve({FIRST: {TASK: ["A"], OTHER: ["B"]}}, {FIRST: {"B": 2}})
        self.replace()
        saved = self.transfer(self.preview())
        self.assertEqual(saved["slots"][FIRST], {TASK: ["B"], OTHER: ["B"]})
        self.assertEqual(saved["days"][FIRST], {"B": 2, task_day_key("B", TASK): 0})

    def test_service_without_explicit_tasks_uses_the_same_connection(self):
        service = "books"
        for key in ("A", "B"):
            self.registry.bind_service_member(ADMIN, service, key, IDS[key])
        tasks = self.registry.plan_tasks(service)
        task = tasks[0]["name"]
        slots = {FIRST: {task: ["A"]}}
        self.registry.save_schedule_draft(
            service, MONTH, run_id=None, dates=[FIRST], tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(ADMIN, service, MONTH, slots, chat_id=None, message_id=None)
        self.registry.set_replacement(service, FIRST, task, "A", "B", IDS["B"], "", "admin", ADMIN)
        plan = self.registry.get_schedule_plan(service, MONTH)
        options = schedule_plan.draft_replacement_options(self.registry, plan)
        with patch.object(self.registry, "_connect", wraps=self.registry._connect) as connections:
            saved = self.registry.transfer_draft_replacements(
                ADMIN, service, MONTH, schedule_plan.revision(plan), options, {},
            )
        self.assertEqual(saved["slots"], {FIRST: {task: ["B"]}})
        connections.assert_called_once_with()

    def test_preview_and_write_share_a_transaction_and_failed_readback_rolls_back(self):
        self.approve({FIRST: {TASK: ["A"]}})
        self.replace()
        before = self.plan()
        preview = self.preview()
        self.registry.on_change = Mock()
        original = schedule_plan.draft_replacement_options
        read = self.registry.get_schedule_plan
        transaction = []

        def recheck(registry, plan, *, connection, source_day=None):
            self.assertTrue(connection.in_transaction)
            transaction.append(connection)
            return original(registry, plan, connection=connection, source_day=source_day)

        def readback(*args, **kwargs):
            plan = read(*args, **kwargs)
            if plan["slots"] != before["slots"]:
                self.assertIs(kwargs["connection"], transaction[0])
                raise sqlite3.OperationalError("readback")
            return plan

        with patch.object(schedule_plan, "draft_replacement_options", side_effect=recheck), \
                patch.object(self.registry, "get_schedule_plan", side_effect=readback), \
                self.assertRaisesRegex(sqlite3.OperationalError, "readback"):
            self.transfer(preview)
        self.registry.on_change.assert_not_called()
        self.assertEqual(self.plan(), before)

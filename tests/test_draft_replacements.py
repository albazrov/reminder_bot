import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import schedule_plan
from bot.service_registry import ServiceRegistry
from bot.services import task_day_key


FIRST, SECOND = "2027-01-03", "2027-01-10"
TASK, OTHER = "звук", "сборка"


class DraftReplacementOptionsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.registry = ServiceRegistry(Path(folder.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.accounts = dict(zip("ABCDE", range(501, 506)))
        for name, account in self.accounts.items():
            self.registry.bind_service_member(1001, "sound", name, account, tasks=[TASK, OTHER])

    def approve(self, slots, *, days=None, tasks=None):
        tasks = tasks or self.registry.plan_tasks("sound")
        working = {"slots": slots, "tasks": tasks, "days": days or {}}
        return self.registry.import_excel_plan(
            1001, "sound", min(slots)[:7], dates=list(slots), **working,
            approved_slot_days=schedule_plan.approved_slot_days(
                working, self.registry.readiness_people("sound"),
            ),
        )

    def replace(self, day, old, new, *, task=TASK, account=None):
        self.assertTrue(self.registry.set_replacement(
            "sound", day, task, old, new, account, "", "admin", 1001,
        ))

    def options(self, plan):
        before = copy.deepcopy(plan)
        with self.registry._connection() as db:
            db.execute("BEGIN")
            with patch.object(self.registry, "_connection", side_effect=AssertionError):
                result = schedule_plan.draft_replacement_options(self.registry, plan, connection=db)
            self.assertEqual(db.total_changes, 0)
        self.assertEqual(plan, before)
        return result

    def test_chains_and_other_dates_use_final_roster_keys_and_leave_other_tasks_alone(self):
        plan = self.approve({FIRST: {TASK: ["A", "E"], OTHER: ["D"]}, SECOND: {TASK: ["B"]}})
        self.replace(FIRST, "A", "Гость", account=999)
        self.replace(FIRST, "Гость", "Имя из Telegram", account=self.accounts["C"])
        self.replace(SECOND, "B", "A")
        plan["slots"][FIRST][OTHER] = ["B"]
        options = self.options(plan)
        self.assertEqual([(o["day"], o["task"], o["proposed"]) for o in options], [
            (FIRST, TASK, ["C", "E"]), (SECOND, TASK, ["A"]),
        ])
        self.assertFalse(any(o["error"] or o["conflict"] for o in options))
        plan["slots"][FIRST][TASK] = ["E", "C"]
        self.assertEqual(self.options(plan), options[1:])

    def test_conflict_offers_whole_task_and_does_not_mix_rosters(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "A", "B")
        plan["slots"][FIRST][TASK] = ["D"]
        option, = self.options(plan)
        self.assertTrue(option["conflict"])
        self.assertEqual(option["current"], ["D"])
        self.assertEqual(option["proposed"], ["B"])
        self.assertFalse(option["error"])

    def test_shifted_date_uses_source_week_even_if_adjacent_month_uses_same_date(self):
        previous, event = "2026-12-27", "2026-12-31"
        self.approve({previous: {TASK: ["D"]}}, days={previous: {"D": 4}})
        plan = self.approve({FIRST: {TASK: ["A"]}}, days={FIRST: {"A": -3}})
        self.replace(event, "D", "E")
        self.assertEqual(self.options(plan), [])
        self.replace(event, "A", "B")
        option, = self.options(plan)
        self.assertEqual((option["day"], option["proposed"], option["offsets"]), (FIRST, ["B"], {"B": -3}))
        self.assertFalse(option["error"])

    def test_multiple_actual_dates_for_one_task_keep_their_own_offsets(self):
        plan = self.approve(
            {FIRST: {TASK: ["A", "B"]}},
            days={FIRST: {task_day_key("A", TASK): -2, task_day_key("B", TASK): 1}},
        )
        self.replace("2027-01-01", "A", "C")
        self.replace("2027-01-04", "B", "D")
        option, = self.options(plan)
        self.assertEqual(option["proposed"], ["C", "D"])
        self.assertEqual(option["offsets"], {"C": -2, "D": 1})
        self.assertEqual(option["current_dates"], {"A": "2027-01-01", "B": "2027-01-04"})
        self.assertEqual(option["proposed_dates"], {"C": "2027-01-01", "D": "2027-01-04"})
        self.assertFalse(option["error"])

    def test_external_account_cannot_borrow_a_roster_namesakes_key(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "A", "B", account=999)
        option, = self.options(plan)
        self.assertIn("состав", option["error"])
        self.assertEqual(option["proposed"], option["current"])

    def test_name_alone_cannot_choose_between_accounts(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "A", "B")
        people = self.registry.readiness_people("sound")
        original = next(p for p in people if p["name"] == "B")
        original["key"] = "B · 502"
        people.append({**original, "key": "B · 902", "telegram_id": 902})
        with patch.object(self.registry, "readiness_people", return_value=people):
            option, = self.options(plan)
            self.assertIn("однозначно", option["error"])
            plan = self.approve({FIRST: {TASK: ["A"]}})
            self.replace(FIRST, "A", "B", account=902)
            option, = self.options(plan)
            self.assertEqual(option["proposed"], ["B · 902"])

    def test_personal_day_change_is_a_conflict_and_sunday_override_is_explicit(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "A", "B")
        self.registry.set_service_member_day(1001, "sound", "B", -1)
        plan["days"] = {FIRST: {task_day_key("A", TASK): 1}}
        option, = self.options(plan)
        self.assertTrue(option["conflict"])
        self.assertEqual(option["offsets"], {"B": 0})
        self.assertEqual(option["current_dates"], {"A": "2027-01-04"})
        self.assertEqual(option["proposed_dates"], {"B": FIRST})

    def test_flexible_window_cannot_be_silently_reduced_to_a_fixed_day(self):
        tasks = [{"name": TASK, "needed": 1, "max": 1, "window": [-2, 1], "default_day": -2}]
        plan = self.approve({FIRST: {TASK: ["A"]}}, tasks=tasks)
        self.replace("2027-01-01", "A", "B")
        option, = self.options(plan)
        self.assertEqual(option["proposed"], ["B"])
        self.assertEqual(option["offsets"], {})
        self.registry.set_service_member_day(1001, "sound", "B", -2)
        option, = self.options(plan)
        self.assertIn("Период", option["error"])

    def test_fixed_first_day_of_a_window_still_conflicts_with_the_whole_window(self):
        tasks = [{"name": TASK, "needed": 1, "max": 1, "window": [-2, 1], "default_day": -2}]
        plan = self.approve({FIRST: {TASK: ["A"]}}, tasks=tasks)
        self.replace("2027-01-01", "A", "B")
        unchanged, = self.options(plan)
        self.assertFalse(unchanged["conflict"])
        edited = self.registry.set_schedule_day(1001, "sound", FIRST[:7], FIRST, "A", -2, task=TASK)
        option, = self.options(edited)
        self.assertTrue(option["conflict"])
        self.assertFalse(option["error"])
        self.assertEqual(option["current_dates"], {"A": "2027-01-01"})
        self.assertEqual(option["current_windows"], {})
        self.assertEqual(option["proposed_windows"], {"B": ("2027-01-01", "2027-01-04")})

    def test_changed_window_end_is_a_conflict_even_with_the_same_first_day(self):
        tasks = [{"name": TASK, "needed": 1, "max": 1, "window": [-2, 1], "default_day": -2}]
        plan = self.approve({FIRST: {TASK: ["A"]}}, tasks=tasks)
        self.replace("2027-01-01", "A", "B")
        plan["tasks"][0]["window"] = [-2, 2]
        option, = self.options(plan)
        self.assertTrue(option["conflict"])
        self.assertEqual(option["current_windows"], {"A": ("2027-01-01", "2027-01-05")})
        self.assertIn("Период", option["error"])

    def test_fixed_approval_cannot_turn_into_a_range_when_transferred(self):
        tasks = [{"name": TASK, "needed": 1, "max": 1, "window": [-2, 1], "default_day": -2}]
        self.approve({FIRST: {TASK: ["A"]}}, tasks=tasks, days={FIRST: {"A": -2}})
        self.replace("2027-01-01", "A", "B")
        edited = self.registry.set_schedule_day(1001, "sound", FIRST[:7], FIRST, "A", None)
        option, = self.options(edited)
        self.assertTrue(option["conflict"])
        self.assertEqual(option["current_windows"], {"A": ("2027-01-01", "2027-01-04")})
        self.assertEqual(option["proposed_windows"], {})
        self.assertEqual(option["offsets"], {"B": -2})

    def test_missing_date_or_task_cannot_be_recreated_by_transfer(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "A", "B")
        for field in ("dates", "tasks"):
            with self.subTest(field=field):
                option, = self.options({**plan, field: []})
                self.assertIn("черновике", option["error"])

    def test_existing_substitute_on_a_different_day_still_needs_a_choice(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "A", "B")
        plan["slots"][FIRST][TASK] = ["B"]
        plan["days"] = {FIRST: {"B": 2}}
        option, = self.options(plan)
        self.assertTrue(option["conflict"])
        self.assertEqual(option["current_dates"], {"B": "2027-01-05"})
        self.assertEqual(option["proposed_dates"], {"B": FIRST})
        self.assertEqual(option["offsets"], {"B": 0})

    def test_unmatched_override_cannot_silently_drop_a_person(self):
        plan = self.approve({FIRST: {TASK: ["A"]}})
        self.replace(FIRST, "Гость", "B")
        option, = self.options(plan)
        self.assertIn("исходное назначение", option["error"])
        self.assertEqual(option["proposed"], ["A"])

    def test_return_chain_and_reapproved_replacements_are_skipped(self):
        slots = {FIRST: {TASK: ["A"]}}
        plan = self.approve(slots)
        self.replace(FIRST, "A", "B")
        self.replace(FIRST, "B", "A")
        self.assertEqual(self.options(plan), [])
        self.replace(FIRST, "A", "C")
        option, = self.options(plan)
        self.assertEqual(option["proposed"], ["C"])
        self.assertEqual(self.options(self.approve(slots)), [])

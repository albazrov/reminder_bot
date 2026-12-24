import asyncio
import logging
import json
from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from aiogram.exceptions import TelegramBadRequest

from bot import schedule_editor, schedule_plan, together_approval
from bot.service_registry import ServiceRegistry, StaleTogetherConfirmation
from tests.test_schedule_plan import fake_bot


class TogetherApprovalTest(unittest.TestCase):
    def setUp(self):
        clock = patch("bot.service_registry._current_month", return_value="2026-12")
        clock.start()
        self.addCleanup(clock.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.r = ServiceRegistry(Path(folder.name) / "private" / "registry.sqlite3")
        self.r.initialize(1001, -10001)
        self.tasks = {}
        for service, name, user in (("sound", "Ivan", 111), ("kitchen", "Luda", 222)):
            self.r.set_service_enabled(1001, service, True)
            task = self.r.list_service_tasks(service)[0]["name"]
            self.tasks[service] = task
            self.r.set_service_task_day(1001, service, task, 0)
            self.r.bind_service_member(1001, service, name, user, tasks=[task])
        self.r.bind_service_member(1001, "sound", "Other", 333, tasks=[self.tasks["sound"]])
        self.r.set_member_together(1001, "sound", "Ivan", "kitchen", "Luda")

    def save(self, service, day, *, approved=False, name=None, month="2027-01"):
        name = name or {"sound": "Ivan", "kitchen": "Luda"}[service]
        people = self.r.readiness_people(service)
        key = next(p["key"] for p in people if p["name"] == name)
        slots = {day: {self.tasks[service]: [key]}}
        task_day = next(t["day"] for t in self.r.plan_tasks(service) if t["name"] == self.tasks[service])
        self.r.save_schedule_draft(
            service, month, run_id=None, dates=[day],
            tasks=[{"name": self.tasks[service], "needed": 1, "max": 1, "day": task_day}],
            slots=slots, last_served={},
        )
        if approved:
            self.r.approve_schedule_plan(1001, service, month, slots, chat_id=None, message_id=None)
        return self.r.get_schedule_plan(service, month)

    def edit(self, day):
        key = next(p["key"] for p in self.r.readiness_people("sound") if p["name"] == "Ivan")
        return self.r.set_schedule_slots(1001, "sound", "2027-01", {
            day: {self.tasks["sound"]: [key]},
        })

    def test_new_plan_names_services_and_exact_dates_are_private(self):
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.assertEqual(len(check.warnings), 1)
        for text in ("Ivan", "Luda", "10.01.2027", "03.01.2027", "Кухня"):
            self.assertIn(text, check.warnings[0])
        # A warning is not persisted as public task-assignment warning text.
        self.assertNotIn("Вместе", schedule_plan.publication_text(
            self.r.get_service("sound"), plan, self.r.readiness_people("sound"),
            schedule_plan.window_of(self.r, "sound"), self.r.get_readiness_settings("sound"),
        ))

    def test_ambiguous_prior_replacements_recheck_all_links_only_for_new_plan(self):
        from bot.assignment_fields import AssignmentFieldResolutionError

        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03", approved=True)
        original = together_approval._assignments

        def resolve(registry, source, *args, **kwargs):
            if source is plan and not kwargs.get("draft"):
                raise AssignmentFieldResolutionError("ambiguous")
            return original(registry, source, *args, **kwargs)

        with patch.object(together_approval, "_assignments", side_effect=resolve):
            check = together_approval.check_plan(self.r, plan)
            self.assertIn("10.01.2027", check.warnings[0])
            with self.assertRaises(AssignmentFieldResolutionError):
                together_approval._conflicts(self.r, plan, replacements=[])

    def test_unapproved_peer_does_not_require_confirmation(self):
        self.save("kitchen", "2027-01-10")
        plan = self.save("sound", "2027-01-03")
        self.assertEqual(together_approval.check_plan(self.r, plan).warnings, ())

    def test_peer_working_changes_do_not_replace_approved_dates(self):
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03")
        captured = together_approval.check_plan(self.r, plan)
        peer = self.r.get_schedule_plan("kitchen", "2027-01")
        self.r.set_schedule_slots(1001, "kitchen", "2027-01", {
            "2027-01-03": peer["slots"]["2027-01-10"],
        })
        self.r.check_together_revision("sound", captured.revisions)
        self.assertIn("10.01.2027", together_approval.check_plan(self.r, plan).warnings[0])

    def test_new_poll_answer_does_not_invalidate_published_dates_confirmation(self):
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03")
        captured = together_approval.check_plan(self.r, plan)
        self.r.create_readiness_run("kitchen", "2027-01", status="open",
                                    dates=["2027-01-03", "2027-01-10"], poll_id="new-answer")
        self.r.record_readiness_answer("new-answer", 222, "", "Luda", ["2027-01-03"])
        self.r.check_together_revision("sound", captured.revisions)
        self.assertEqual(together_approval.check_plan(self.r, plan).warnings, captured.warnings)

    def test_unchanged_old_conflict_is_not_reported_again(self):
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03", approved=True)
        self.assertEqual(together_approval.check_plan(self.r, plan).warnings, ())

    def test_edit_warns_and_fixing_conflict_does_not_warn(self):
        self.save("kitchen", "2027-01-10", approved=True)
        self.save("sound", "2027-01-10", approved=True)
        self.assertTrue(together_approval.check_plan(self.r, self.edit("2027-01-17")).warnings)
        self.assertEqual(together_approval.check_plan(self.r, self.edit("2027-01-10")).warnings, ())

    def test_multiple_pairs_are_all_listed(self):
        self.r.bind_service_member(1001, "kitchen", "Peer2", 444, tasks=[self.tasks["kitchen"]])
        self.r.set_member_together(1001, "sound", "Other", "kitchen", "Peer2")
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03")
        other = next(p["key"] for p in self.r.readiness_people("sound") if p["name"] == "Other")
        plan["slots"]["2027-01-03"][self.tasks["sound"]].append(other)
        warnings = together_approval.check_plan(self.r, plan).warnings
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("Ivan" in warning and "Luda" in warning for warning in warnings))
        self.assertTrue(any("Other" in warning and "Peer2" in warning for warning in warnings))

    def alias_slots(self, service, alias, user):
        self.r.bind_service_member(1001, service, alias, user, tasks=[self.tasks[service]])
        # A legacy saved plan can retain the alternate roster name after identity merging.
        slots = {"2027-01-03": {self.tasks[service]: [alias]}}
        with self.r._connection() as db:
            db.execute("UPDATE schedule_plans SET slots_json=?, approved_json=? WHERE service_id=? AND month='2027-01'",
                       (json.dumps(slots), json.dumps(slots), service))

    def test_old_own_alias_does_not_hide_edit_or_outgoing_replacement(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.save("sound", "2027-01-03", approved=True)
        self.alias_slots("sound", "IvanOld", 111)
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 1, 3), self.tasks["sound"], "IvanOld", {"name": "Other", "telegram_id": 333},
        )
        self.assertIn("После замены: нет назначений", check.warnings[0])
        plan = self.r.set_schedule_slots(1001, "sound", "2027-01", {
            "2027-01-10": {self.tasks["sound"]: ["IvanOld"]},
        })
        self.assertIn("После утверждения: 10.01.2027", together_approval.check_plan(self.r, plan).warnings[0])

    def test_old_peer_alias_does_not_create_false_conflict(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.alias_slots("kitchen", "LudaOld", 222)
        plan = self.save("sound", "2027-01-03")
        self.assertEqual(together_approval.check_plan(self.r, plan).warnings, ())

    def test_old_alias_keeps_individual_day_before_identity_comparison(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], None)
        self.r.set_service_member_day(1001, "sound", "Ivan", -3)
        self.save("sound", "2027-01-03", approved=True)
        self.alias_slots("sound", "IvanOld", 111)
        plan = self.r.get_schedule_plan("sound", "2027-01")
        plan["approved"] = None  # A new draft retaining the saved alias.
        self.assertIn("После утверждения: 31.12.2026", together_approval.check_plan(self.r, plan).warnings[0])
        check = together_approval.check_replacement(
            self.r, "sound", date(2026, 12, 31), self.tasks["sound"], "IvanOld", {"name": "Other", "telegram_id": 333},
        )
        self.assertIn("После замены: нет назначений", check.warnings[0])

    def test_alias_metadata_does_not_duplicate_incoming_telegram_identity(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.bind_service_member(1001, "sound", "IvanOld", 111, tasks=[self.tasks["sound"]])
        self.save("sound", "2027-01-03", approved=True, name="Other")
        self.r.set_replacement("sound", "2027-01-03", self.tasks["sound"],
                               "Other", "Telegram display name", 111, "", "admin", 1001)
        plan = self.r.get_schedule_plan("sound", "2027-01")
        people = self.r.readiness_people("sound")
        keys = together_approval._member_keys(self.r, "sound", people)
        effective = together_approval._assignments(self.r, plan, people, keys)
        self.assertIn(keys["Ivan"], effective[date(2027, 1, 3)][self.tasks["sound"]])
        # Reverting the replacement through publication must warn that Ivan loses the common day.
        self.assertTrue(together_approval.check_plan(self.r, plan).warnings)

    def test_replacement_checks_outgoing_and_incoming_members(self):
        self.save("kitchen", "2027-01-10", approved=True)
        self.save("sound", "2027-01-10", approved=True)
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 1, 10), self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333},
        )
        self.assertIn("После замены: нет назначений", check.warnings[0])
        self.save("sound", "2027-01-03", approved=True, name="Other")
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 1, 3), self.tasks["sound"], "Other", {"name": "Ivan", "telegram_id": 111},
        )
        self.assertIn("После замены: 03.01.2027", check.warnings[0])

    def test_replacement_resolving_conflict_is_allowed(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.save("sound", "2027-01-03", approved=True, name="Other")
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 1, 3), self.tasks["sound"], "Other", {"name": "Ivan", "telegram_id": 111},
        )
        self.assertEqual(check.warnings, ())

    def test_actual_task_days_are_compared(self):
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03")
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], 1)
        plan = self.r.get_schedule_plan("sound", "2027-01")
        self.assertIn("04.01.2027", together_approval.check_plan(self.r, plan).warnings[0])

    def test_peer_replacements_are_included(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.set_replacement("kitchen", "2027-01-03", self.tasks["kitchen"],
                               "Luda", "Someone", None, "", "admin", 1001)
        plan = self.save("sound", "2027-01-03")
        self.assertIn("В утверждённом графике: нет назначений", together_approval.check_plan(self.r, plan).warnings[0])

    def test_individual_day_changes_actual_date(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], None)
        self.r.set_service_member_day(1001, "sound", "Ivan", -3)
        plan = self.save("sound", "2027-01-03")
        self.assertIn("31.12.2026", together_approval.check_plan(self.r, plan).warnings[0])

    def test_replacement_at_month_boundary_checks_source_month(self):
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], None)
        self.r.set_service_member_day(1001, "sound", "Ivan", -3)
        self.save("sound", "2027-01-03", approved=True)
        check = together_approval.check_replacement(
            self.r, "sound", date(2026, 12, 31), self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333},
        )
        self.assertIn("После замены: нет назначений", check.warnings[0])
        self.assertIn("2027-01", check.revisions)

    def boundary_plans(self):
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], -6)
        self.r.set_service_task_day(1001, "kitchen", self.tasks["kitchen"], 1)
        self.save("kitchen", "2027-01-31", approved=True)
        plan = self.save("sound", "2027-02-07", month="2027-02")
        self.r.approve_schedule_plan(
            1001, "sound", "2027-02", plan["slots"], chat_id=None, message_id=None,
            approved_slot_days=schedule_plan.approved_slot_days(plan, self.r.readiness_people("sound")),
        )
        return self.r.get_schedule_plan("sound", "2027-02")

    def frozen_save(self, service, day, month):
        plan = self.save(service, day, month=month)
        self.r.approve_schedule_plan(
            1001, service, month, plan["slots"], chat_id=None, message_id=None,
            approved_slot_days=schedule_plan.approved_slot_days(plan, self.r.readiness_people(service)),
        )
        return self.r.get_schedule_plan(service, month)

    def test_adjacent_approvals_use_same_actual_scope_for_both_people(self):
        for service in ("sound", "kitchen"):
            self.r.set_service_task_day(1001, service, self.tasks[service], 1)
            self.frozen_save(service, "2027-01-31", "2027-01")
        self.frozen_save("kitchen", "2027-02-07", "2027-02")
        plan = self.save("sound", "2027-02-07", month="2027-02")
        check = together_approval.check_plan(self.r, plan)
        self.assertEqual(check.warnings, ())
        self.frozen_save("sound", "2027-01-24", "2027-01")
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.check_together_revision("sound", check.revisions)

    def test_outside_calendar_peer_day_can_be_covered_by_own_next_month(self):
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], -6)
        self.r.set_service_task_day(1001, "kitchen", self.tasks["kitchen"], 1)
        self.frozen_save("sound", "2027-03-07", "2027-03")
        peer = self.save("kitchen", "2027-02-21", month="2027-02")
        key = next(p["key"] for p in self.r.readiness_people("kitchen") if p["name"] == "Luda")
        slots = {day: {self.tasks["kitchen"]: [key]} for day in ("2027-02-21", "2027-02-28")}
        self.r.save_schedule_draft("kitchen", "2027-02", run_id=None, dates=list(slots),
                                   tasks=peer["tasks"], slots=slots, last_served={})
        peer = self.r.get_schedule_plan("kitchen", "2027-02")
        self.r.approve_schedule_plan(1001, "kitchen", "2027-02", slots, chat_id=None, message_id=None,
                                     approved_slot_days=schedule_plan.approved_slot_days(peer, self.r.readiness_people("kitchen")))
        plan = self.save("sound", "2027-02-28", month="2027-02")
        self.assertEqual(together_approval.check_plan(self.r, plan).warnings, ())

    def test_adjacent_own_approval_retains_day_after_replacement(self):
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], 1)
        self.r.set_service_task_day(1001, "kitchen", self.tasks["kitchen"], 1)
        self.frozen_save("sound", "2027-01-31", "2027-01")
        self.frozen_save("kitchen", "2027-01-31", "2027-01")
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], -6)
        self.frozen_save("sound", "2027-02-07", "2027-02")
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 2, 1), self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333},
        )
        self.assertEqual(check.warnings, ())

    def test_removing_duplicate_does_not_repeat_old_aggregate_conflict(self):
        for service in ("sound", "kitchen"):
            self.r.set_service_task_day(1001, service, self.tasks[service], 1)
            self.frozen_save(service, "2027-01-31", "2027-01")
        self.frozen_save("kitchen", "2027-02-07", "2027-02")
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], -6)
        self.frozen_save("sound", "2027-02-07", "2027-02")
        # Luda already serves Feb1/Feb8, Ivan Feb1. Removing one of his two
        # Feb1 assignments leaves the same aggregate discrepancy at Feb8.
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 2, 1), self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333},
        )
        self.assertEqual(check.warnings, ())
        other = next(p["key"] for p in self.r.readiness_people("sound") if p["name"] == "Other")
        plan = self.r.set_schedule_slots(1001, "sound", "2027-02", {
            "2027-02-07": {self.tasks["sound"]: [other]},
        })
        self.assertEqual(together_approval.check_plan(self.r, plan).warnings, ())

    def test_edit_compares_peer_actual_date_from_previous_source_month(self):
        plan = self.boundary_plans()
        self.r.set_service_task_day(1001, "sound", self.tasks["sound"], -5)
        plan = self.r.get_schedule_plan("sound", "2027-02")
        check = together_approval.check_plan(self.r, plan)
        self.assertIn("После утверждения: 02.02.2027", check.warnings[0])
        self.assertIn("В утверждённом графике: 01.02.2027", check.warnings[0])
        self.save("kitchen", "2027-01-24", approved=True)
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.check_together_revision("sound", check.revisions)

    def test_replacement_checks_and_guards_peer_previous_source_month(self):
        self.boundary_plans()
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 2, 1), self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333},
        )
        self.assertIn("В утверждённом графике: 01.02.2027", check.warnings[0])
        self.save("kitchen", "2027-01-24", approved=True)
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.set_replacement("sound", "2027-02-01", self.tasks["sound"], "Ivan", "Other", 333,
                                   "", "admin", 1001, expected_together=check.revisions)

    def test_changed_peer_invalidates_approval_and_replacement_atomically(self):
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03", approved=True)
        check = together_approval.check_plan(self.r, plan)
        self.save("kitchen", "2027-01-10", approved=True)
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                         chat_id=None, message_id=None, expected_together=check.revisions)
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.set_replacement("sound", "2027-01-03", self.tasks["sound"],
                                   "Ivan", "Other", 333, "", "admin", 1001,
                                   expected_together=check.revisions)
        self.assertEqual(self.r.list_replacements("sound", "2027-01-03"), [])

    def test_excel_import_rejects_changed_peer_inside_transaction(self):
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.save("kitchen", "2027-01-10", approved=True)
        with self.assertRaises(StaleTogetherConfirmation):
            self.r.import_excel_plan(1001, "sound", "2027-01", dates=plan["dates"],
                                     tasks=plan["tasks"], slots=plan["slots"], days=plan["days"],
                                     expected_together=check.revisions)
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])

    def test_adjacent_source_week_replacement_cannot_create_phantom_shared_day(self):
        task = self.tasks["sound"]
        self.r.bind_service_member(1001, "sound", "Someone", 444, tasks=[task])
        for month, sunday, name, offset in (("2027-01", "2027-01-31", "Other", 1),
                                             ("2027-02", "2027-02-07", "Someone", -6)):
            self.r.save_schedule_draft("sound", month, run_id=None, dates=[sunday],
                                       tasks=[{"name": task, "needed": 1, "max": 1, "day": offset}],
                                       slots={sunday: {task: [name]}}, last_served={})
            self.r.approve_schedule_plan(1001, "sound", month, {sunday: {task: [name]}},
                                         chat_id=None, message_id=None,
                                         approved_slot_days={sunday: {task: {name: offset}}})
        self.r.set_replacement("sound", "2027-02-01", task, "Other", "Ivan", 111, "", "admin", 1001)
        plan = self.r.get_schedule_plan("sound", "2027-02")
        people = self.r.readiness_people("sound")
        keys = together_approval._member_keys(self.r, "sound", people)
        assignments = together_approval._assignments(self.r, plan, people, keys)
        self.assertEqual(assignments[date(2027, 2, 1)][task], ["Someone"])
        january = self.r.get_schedule_plan("sound", "2027-01")
        assignments = together_approval._assignments(self.r, january, people, keys)
        self.assertEqual(assignments[date(2027, 2, 1)][task], ["Ivan"])

    def test_stale_publication_sends_nothing(self):
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.save("kitchen", "2027-01-10", approved=True)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        with self.assertRaises(StaleTogetherConfirmation):
            asyncio.run(schedule_plan.publish(
                bot, self.r, self.r.get_service("sound"), plan, 1001,
                logging.getLogger("test-together-approval"), 4096,
                expected_together=check.revisions,
            ))
        bot.send_message.assert_not_awaited()

    def test_explicit_acceptance_publishes_without_private_warning(self):
        self.save("kitchen", "2027-01-10", approved=True)
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        saved = asyncio.run(schedule_plan.publish(
            bot, self.r, self.r.get_service("sound"), plan, 1001,
            logging.getLogger("test-together-approval"), 4096,
            expected_together=check.revisions,
        ))
        self.assertIsNotNone(saved["approved"])
        self.assertTrue(check.warnings)
        for call in bot.send_message.await_args_list:
            body = call.args[1] if len(call.args) > 1 else call.kwargs.get("text", "")
            self.assertNotIn("Luda", body)
            self.assertNotIn("Нарушится совместное", body)
        self.assertEqual(self.r.get_schedule_plan("kitchen", "2027-01")["dates"], ["2027-01-10"])

    def test_rejected_new_publication_is_removed_without_retrying_approval(self):
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()

        async def change_peer(*args, **kwargs):
            self.save("kitchen", "2027-01-10", approved=True)
            return SimpleNamespace(message_id=55)

        bot.send_message.side_effect = change_peer
        original = self.r.approve_schedule_plan
        with patch.object(self.r, "approve_schedule_plan", wraps=original) as approve:
            with self.assertRaises(StaleTogetherConfirmation):
                asyncio.run(schedule_plan.publish(
                    bot, self.r, self.r.get_service("sound"), plan, 1001,
                    logging.getLogger("test-together-approval"), 4096, expected_together=check.revisions,
                ))
            self.assertEqual(len([call for call in approve.call_args_list if call.args[1] == "sound"]), 1)
        bot.delete_message.assert_awaited_once_with(-100555, 55)
        bot.pin_chat_message.assert_not_awaited()
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])

    def test_guarded_update_keeps_original_payload_on_rejected_new_post(self):
        for mode in ("text", "png"):
            with self.subTest(mode=mode):
                self.save("kitchen", "2027-01-03", approved=True)
                plan = self.save("sound", "2027-01-03")
                self.r.set_group_chat(1001, "sound", -100555, enabled=True)
                self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                             chat_id=-100555, message_id=41, publication_format=mode)
                with self.r._connection() as db:
                    db.execute("UPDATE schedule_plans SET approval_warnings_json=? WHERE service_id='sound' AND month='2027-01'",
                               (json.dumps(["saved-warning"]),))
                other = next(p["key"] for p in self.r.readiness_people("sound") if p["name"] == "Other")
                plan = self.r.set_schedule_slots(1001, "sound", "2027-01", {
                    "2027-01-03": {self.tasks["sound"]: [other]},
                })
                check = together_approval.check_plan(self.r, plan)
                bot = fake_bot()
                bot.edit_message_media = AsyncMock()
                calls = []

                async def change_peer(*args, **kwargs):
                    calls.append((args, kwargs))
                    if len(calls) == 1:
                        self.save("kitchen", "2027-01-10", approved=True)
                    return SimpleNamespace(message_id=55)

                bot.send_photo = AsyncMock(side_effect=change_peer)
                bot.send_message.side_effect = change_peer
                with (patch.object(schedule_plan, "plan_png", return_value=b"old-png"),
                      patch("bot.schedule_png.fits_telegram_photo", return_value=True)):
                    with self.assertRaises(StaleTogetherConfirmation):
                        asyncio.run(schedule_plan.publish(
                            bot, self.r, self.r.get_service("sound"), plan, 1001,
                            logging.getLogger("test-together-approval"), 4096,
                            expected_together=check.revisions, mode=mode,
                            png_data=b"new-png" if mode == "png" else None,
                        ))
                self.assertEqual(len(calls), 1)
                bot.edit_message_text.assert_not_awaited()
                bot.edit_message_media.assert_not_awaited()
                bot.delete_message.assert_awaited_once_with(-100555, 55)
                saved = self.r.get_schedule_plan("sound", "2027-01")
                self.assertEqual(saved["message_ids"], [41])
                self.assertEqual(saved["approved"]["2027-01-03"][self.tasks["sound"]], ["Ivan"])

    def test_rejected_format_switch_retains_original_text_post(self):
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                     chat_id=-100555, message_id=41)
        plan = self.r.get_schedule_plan("sound", "2027-01")
        check = together_approval.check_plan(self.r, plan)
        bot = fake_bot()
        bot.edit_message_media = AsyncMock()

        async def change_peer(*args, **kwargs):
            self.save("kitchen", "2027-01-10", approved=True)
            return SimpleNamespace(message_id=55)

        bot.send_photo = AsyncMock(side_effect=change_peer)
        with patch("bot.schedule_png.fits_telegram_photo", return_value=True):
            with self.assertRaises(StaleTogetherConfirmation):
                asyncio.run(schedule_plan.publish(
                    bot, self.r, self.r.get_service("sound"), plan, 1001,
                    logging.getLogger("test-together-approval"), 4096,
                    expected_together=check.revisions, mode="png", png_data=b"new-png",
                ))
        bot.edit_message_media.assert_not_awaited()
        bot.delete_message.assert_awaited_once_with(-100555, 55)
        saved = self.r.get_schedule_plan("sound", "2027-01")
        self.assertEqual(saved["message_ids"], [41])
        self.assertEqual(saved["publication_format"], "text")

    def test_max_fallback_stale_cleanup_accepts_already_deleted_parts(self):
        for missing in (False, True):
            with self.subTest(already_missing=missing):
                self.save("kitchen", "2027-01-03", approved=True)
                plan = self.save("sound", "2027-01-03")
                self.r.set_group_chat(1001, "sound", -100555, enabled=True)
                check = together_approval.check_plan(self.r, plan)
                bot = fake_bot()
                sent = []

                async def fail_second_part(*args, **kwargs):
                    sent.append(True)
                    if len(sent) > 1:
                        raise RuntimeError("second part rejected")
                    self.save("kitchen", "2027-01-10", approved=True)
                    return SimpleNamespace(message_id=55)

                bot.send_message.side_effect = fail_second_part
                if missing:
                    bot.delete_message.side_effect = TelegramBadRequest(method=None, message="Bad Request: message to delete not found")
                service = {**self.r.get_service("sound"), "max_chat_id": 123}
                with patch.object(schedule_plan, "_max_publication", return_value=None):
                    with self.assertRaises(StaleTogetherConfirmation):
                        asyncio.run(schedule_plan.publish(
                            bot, self.r, service, plan, 1001, logging.getLogger("test-together-approval"),
                            60, expected_together=check.revisions,
                        ))
                self.assertEqual(bot.delete_message.await_count, 1)
                self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])

    def test_failed_rollback_is_reported_as_unsaved_publication(self):
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()

        async def change_peer(*args, **kwargs):
            self.save("kitchen", "2027-01-10", approved=True)
            return SimpleNamespace(message_id=55)

        bot.send_message.side_effect = change_peer
        bot.delete_message.side_effect = RuntimeError("cannot delete")
        with patch.object(self.r, "mark_schedule_publication_stale", side_effect=RuntimeError("cannot mark")):
            with self.assertRaises(schedule_plan.PublishedNotSaved):
                asyncio.run(schedule_plan.publish(
                    bot, self.r, self.r.get_service("sound"), plan, 1001,
                    logging.getLogger("test-together-approval"), 4096, expected_together=check.revisions,
                ))
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])

    def _guarded_poll_call(self, bot, name="cleanup"):
        from bot.replacement import finish_replacement
        from zoneinfo import ZoneInfo
        self.save("sound", "2027-01-03", approved=True)
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.create_replacement_poll(name, "sound", "2027-01-03", self.tasks["sound"],
                                       "Ivan", 111, -10001, 201, 1001, "2027-01-02T00:00:00+00:00")
        check = together_approval.check_replacement(self.r, "sound", date(2027, 1, 3),
                                                   self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333})
        return finish_replacement(
            bot, self.r, self.r.get_replacement_poll(name), {"name": "Other", "telegram_id": 333},
            source="admin", actor_id=1001, admin_actor_id=1001, tz=ZoneInfo("UTC"),
            logger=logging.getLogger("test"), report_limit=4096, expected_together=check.revisions,
        )

    def test_committed_poll_is_stopped_before_cancellable_announcement(self):
        bot = fake_bot()
        async def run():
            entered = asyncio.Event()
            async def announce(*args, **kwargs):
                bot.stop_poll.assert_awaited_once()
                entered.set()
                await asyncio.Event().wait()
            with patch("bot.replacement._announce_replacement", side_effect=announce):
                task = asyncio.create_task(self._guarded_poll_call(bot))
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(self.r.get_replacement_poll("cleanup")["filled"])
            bot.stop_poll.assert_awaited_once()
        asyncio.run(run())

    def test_shutdown_drain_waits_for_committed_poll_stop_after_handler_cancellation(self):
        from bot.app import _drain_update_handlers
        bot = fake_bot()
        async def run():
            entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
            async def stop(*args, **kwargs):
                self.assertEqual(self.r.get_confirmation("sound", "2027-01-03", self.tasks["sound"], 333), "confirmed")
                entered.set()
                await release.wait()
                stopped.set()
            bot.stop_poll.side_effect = stop
            task = asyncio.create_task(self._guarded_poll_call(bot))
            await asyncio.wait_for(entered.wait(), 2)
            drain = asyncio.create_task(_drain_update_handlers(
                SimpleNamespace(_handle_update_tasks={task}), logging.getLogger("test"), timeout=0))
            await asyncio.sleep(0.01)
            self.assertFalse(drain.done())
            self.assertFalse(stopped.is_set())
            release.set()
            await asyncio.wait_for(drain, 2)
            self.assertTrue(stopped.is_set())
            self.assertTrue(task.cancelled())
        asyncio.run(run())

    def test_shutdown_handler_and_jobs_share_one_deadline(self):
        from bot.app import _drain_shutdown_tasks, _drain_update_handlers
        for cleanup in (0, 10):
            with self.subTest(cleanup=cleanup):
                async def run():
                    loop = asyncio.get_running_loop()
                    start, elapsed, waits = 1000.0, [0], []
                    async def worker(extra=0):
                        try:
                            await asyncio.Event().wait()
                        finally:
                            elapsed[0] += extra
                    async def wait(tasks, *, timeout):
                        await asyncio.sleep(0)
                        pending = {task for task in tasks if not task.done()}
                        if not pending:
                            return set(tasks), set()
                        waits.append(timeout)
                        elapsed[0] += timeout
                        return set(tasks) - pending, pending
                    with patch.object(loop, "time", side_effect=lambda: start + elapsed[0]), \
                            patch("bot.app.asyncio.wait", side_effect=wait):
                        deadline = loop.time() + 20
                        handler = asyncio.create_task(worker(cleanup))
                        await _drain_update_handlers(SimpleNamespace(_handle_update_tasks={handler}),
                                                     logging.getLogger("test"), deadline=deadline)
                        job = asyncio.create_task(worker())
                        await _drain_shutdown_tasks({job}, logging.getLogger("test"), deadline=deadline)
                    self.assertEqual(waits, [10, 10 - cleanup])
                    self.assertEqual(elapsed[0], 20)
                asyncio.run(run())

    def test_shutdown_cleanup_does_not_wait_for_stuck_network_forever(self):
        from bot.app import _drain_shutdown_tasks
        async def run():
            entered = asyncio.Event()
            async def handler():
                try:
                    entered.set()
                    await asyncio.Event().wait()
                finally:
                    await asyncio.Event().wait()  # A blocked cleanup HTTP request.
            task = asyncio.create_task(handler())
            await entered.wait()
            loop = asyncio.get_running_loop()
            started = loop.time()
            await _drain_shutdown_tasks({task}, logging.getLogger("test"), deadline=started - 9.98)
            self.assertLess(loop.time() - started, 0.5)
            await asyncio.gather(task, return_exceptions=True)
        asyncio.run(run())

    def test_cancelled_committed_replacement_notices_survive_reopen(self):
        from bot.replacement import deliver_replacement_notices
        bot = fake_bot()
        async def run():
            entered, release = asyncio.Event(), asyncio.Event()
            async def stop(*args, **kwargs):
                entered.set()
                await release.wait()
            bot.stop_poll.side_effect = stop
            task = asyncio.create_task(self._guarded_poll_call(bot))
            await entered.wait()
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            reopened = ServiceRegistry(self.r.path)
            self.assertTrue(reopened.pending_replacement_notices())
            async def sent(*args, **kwargs):
                self.assertGreaterEqual(bot.stop_poll.await_count, 1)
                self.assertEqual(reopened.pending_replacement_poll_stops(), [])
                return SimpleNamespace(message_id=55)
            bot.send_message.side_effect = sent
            await deliver_replacement_notices(bot, reopened, logging.getLogger("test"))
            self.assertEqual(reopened.pending_replacement_notices(), [])
            self.assertTrue(any("Вы назначены" in call.args[1] for call in bot.send_message.await_args_list))
        asyncio.run(run())

    def test_delayed_replacement_notice_is_skipped_when_superseded(self):
        from bot.replacement import deliver_replacement_notices
        for change in ("overwrite", "chain", "approval"):
            with self.subTest(change=change):
                bot = fake_bot()
                self.r.bind_service_member(1001, "sound", "Later", 444, tasks=[self.tasks["sound"]])
                with patch("bot.replacement._announce_replacement", new=AsyncMock(return_value=[])):
                    asyncio.run(self._guarded_poll_call(bot, name="delayed-" + change))
                self.assertTrue(self.r.pending_replacement_notices())
                if change == "approval":
                    self.save("sound", "2027-01-03", approved=True, name="Other")
                else:
                    self.r.set_replacement("sound", "2027-01-03", self.tasks["sound"],
                                           "Other" if change == "chain" else "Ivan", "Later", 444,
                                           "", "admin", 1001)
                bot.send_message.reset_mock()
                asyncio.run(deliver_replacement_notices(bot, ServiceRegistry(self.r.path), logging.getLogger("test")))
                bot.send_message.assert_not_awaited()
                self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_cancelled_stale_notice_survives_reopen(self):
        from bot.replacement import deliver_replacement_notices
        from bot.service_registry import StaleReplacementRequest
        bot = fake_bot()
        async def run():
            call = self._guarded_poll_call(bot)
            entered, release = asyncio.Event(), asyncio.Event()
            async def stop(*args, **kwargs):
                entered.set()
                await release.wait()
            bot.stop_poll.side_effect = stop
            with patch.object(self.r, "validate_replacement_request", side_effect=StaleReplacementRequest("stale")):
                task = asyncio.create_task(call)
                await entered.wait()
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            reopened = ServiceRegistry(self.r.path)
            self.assertTrue(reopened.pending_replacement_notices())
            await deliver_replacement_notices(bot, reopened, logging.getLogger("test"))
            self.assertEqual(reopened.pending_replacement_notices(), [])
            self.assertTrue(all("устарел" in call.args[1] for call in bot.send_message.await_args_list))
            self.assertEqual(reopened.list_replacements("sound", "2027-01-03"), [])
        asyncio.run(run())

    def test_replacement_notice_retry_does_not_repeat_known_deliveries(self):
        from bot.replacement import deliver_replacement_notices, _notice
        for recipient in (111, 222):
            self.r.add_service_admin(1001, "sound", recipient)
        notices = [_notice("sound", recipient, "notice", "админы") for recipient in (111, 222)]
        with self.r._connection(notify=False) as connection:
            self.r._record_replacement_notices(connection, notices)
        bot = fake_bot()
        async def sent(recipient, *args, **kwargs):
            if recipient == 222:
                raise RuntimeError("network failure")
        bot.send_message.side_effect = sent
        asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
        self.assertEqual([row["chat_id"] for row in self.r.pending_replacement_notices()], [222])
        bot.send_message.reset_mock(side_effect=True)
        asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
        bot.send_message.assert_not_awaited()  # Backoff leaves room for other notices.
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test"), ids=[notices[1]["id"]]))
        bot.send_message.assert_awaited_once_with(222, "notice", parse_mode=None)
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_approval_result_read_failure_rolls_back_before_commit(self):
        import sqlite3
        plan = self.save("sound", "2027-01-03")
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])
        original, reads = self.r.get_schedule_plan, []
        def read(*args, **kwargs):
            reads.append(True)
            if len(reads) == 2:
                raise sqlite3.OperationalError("result read failed after UPDATE")
            return original(*args, **kwargs)
        with patch.object(self.r, "get_schedule_plan", side_effect=read), self.assertRaises(sqlite3.OperationalError):
            self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                         chat_id=-100555, message_id=55)
        self.assertEqual(len(reads), 2)
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
        self.assertEqual(self.r.list_schedule_cleanup("sound")[0]["message_id"], 55)

    def test_ambiguous_committed_approval_is_reconciled_without_deletion(self):
        for error in (RuntimeError, StaleTogetherConfirmation):
            with self.subTest(error=error):
                plan = self.save("sound", "2027-01-03")
                check = together_approval.check_plan(self.r, plan)
                self.r.set_group_chat(1001, "sound", -100555, enabled=True)
                original = self.r.approve_schedule_plan
                def ambiguous(*args, **kwargs):
                    original(*args, **kwargs)
                    raise error("after commit")
                bot = fake_bot()
                bot.send_message.return_value = SimpleNamespace(message_id=55)
                with patch.object(self.r, "approve_schedule_plan", side_effect=ambiguous) as write:
                    result = asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan,
                                         1001, logging.getLogger("test"), 4096, expected_together=check.revisions))
                self.assertEqual(result["message_ids"], [55])
                self.assertEqual(write.call_count, 1)
                self.assertEqual(self.r.list_schedule_cleanup("sound"), [])
                self.assertNotIn(55, [call.args[1] for call in bot.delete_message.await_args_list])

    def test_replacement_notice_insertion_failure_rolls_back_assignment_and_claim(self):
        import sqlite3
        bot = fake_bot()
        call = self._guarded_poll_call(bot)
        with patch.object(self.r, "_record_replacement_notices", side_effect=sqlite3.OperationalError("notice failed")), \
                self.assertRaises(sqlite3.OperationalError):
            asyncio.run(call)
        self.assertFalse(self.r.get_replacement_poll("cleanup")["filled"])
        self.assertEqual(self.r.list_replacements("sound", "2027-01-03"), [])
        self.assertEqual(self.r.pending_replacement_notices(), [])
        bot.stop_poll.assert_not_awaited()

    def test_replacement_notice_concurrent_retry_sends_only_once(self):
        from bot.replacement import deliver_replacement_notices, _notice
        self.r.add_service_admin(1001, "sound", 111)
        notice = _notice("sound", 111, "notice", "админы")
        with self.r._connection(notify=False) as connection:
            self.r._record_replacement_notices(connection, [notice])
        async def run():
            entered, release = asyncio.Event(), asyncio.Event()
            bot = fake_bot()
            async def sent(*args, **kwargs):
                entered.set()
                await release.wait()
            bot.send_message.side_effect = sent
            first = asyncio.create_task(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
            await entered.wait()
            await deliver_replacement_notices(bot, ServiceRegistry(self.r.path), logging.getLogger("test"))
            bot.send_message.assert_awaited_once()
            release.set()
            await first
            self.assertEqual(self.r.pending_replacement_notices(), [])
        asyncio.run(run())

    def test_committed_approval_callback_failure_does_not_delete_publication(self):
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.on_change = Mock(side_effect=RuntimeError("callback failed"))
        bot = fake_bot()
        result = asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                             logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertEqual(result["message_ids"], [11])
        bot.delete_message.assert_not_awaited()
        self.assertEqual(self.r.list_schedule_cleanup("sound"), [])
        self.assertIsNotNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
        self.r.on_change = None

    def test_notice_batch_rechecks_recipient_acked_or_deferred_during_previous_send(self):
        from bot.replacement import deliver_replacement_notices, _notice
        self.r.add_service_admin(1001, "sound", 222)
        for failure in (False, True):
            with self.subTest(failure=failure):
                notices = [_notice("sound", who, "batch", "админы") for who in (1001, 222)]
                with self.r._connection(notify=False) as connection:
                    self.r._record_replacement_notices(connection, notices)
                async def run():
                    bot, entered, release = fake_bot(), asyncio.Event(), asyncio.Event()
                    async def sent(who, *args, **kwargs):
                        if who == 1001:
                            entered.set()
                            await release.wait()
                        elif failure:
                            raise RuntimeError("network failure")
                    bot.send_message.side_effect = sent
                    job = asyncio.create_task(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
                    await asyncio.wait_for(entered.wait(), 2)
                    await deliver_replacement_notices(bot, self.r, logging.getLogger("test"), ids=[notices[1]["id"]])
                    release.set()
                    await asyncio.wait_for(job, 2)
                    self.assertEqual(sum(call.args[0] == 222 for call in bot.send_message.await_args_list), 1)
                    self.assertEqual(len(self.r.pending_replacement_notices()), int(failure))
                    self.r.complete_replacement_notice(notices[1]["id"])
                asyncio.run(run())

    def test_known_notice_success_is_acked_before_waiter_cancellation(self):
        from bot.replacement import deliver_replacement_notices, _notice
        notice = _notice("sound", 1001, "delivered", "админы")
        with self.r._connection(notify=False) as connection:
            self.r._record_replacement_notices(connection, [notice])
        async def cancel_after_result(awaitable, *, timeout):
            await awaitable
            raise asyncio.CancelledError()
        bot = fake_bot()
        with patch("bot.replacement.asyncio.wait_for", side_effect=cancel_after_result), \
                self.assertRaises(asyncio.CancelledError):
            asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
        bot.send_message.assert_awaited_once()
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_deferred_notice_becoming_due_is_not_discarded(self):
        from bot.replacement import deliver_replacement_notices, _notice
        from bot.service_registry import _utc_now
        notice = _notice("sound", 1001, "pending", "админы")
        with self.r._connection(notify=False) as connection:
            self.r._record_replacement_notices(connection, [notice])
        original, calls, now = self.r.pending_replacement_notices, [], _utc_now()
        def pending(**kwargs):
            calls.append(True)
            if len(calls) == 2:
                self.r.defer_replacement_notice(notice["id"])
            return original(**kwargs)
        bot = fake_bot()
        with patch.object(self.r, "pending_replacement_notices", side_effect=pending), \
                patch("bot.service_registry._utc_now", side_effect=[now, now, "2099-01-01T00:00:00+00:00"]):
            asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
        bot.send_message.assert_not_awaited()
        self.assertEqual(len(self.r.pending_replacement_notices()), 1)

    def test_notice_revalidates_route_and_assignment_after_poll_stop(self):
        for change in ("chat", "thread", "assignment"):
            with self.subTest(change=change):
                self.r.set_group_chat(1001, "sound", -100555, enabled=True)
                self.r.set_group_thread(1001, "sound", -100555, 10)
                self.r.bind_service_member(1001, "sound", "Later", 444, tasks=[self.tasks["sound"]])
                async def run():
                    bot, entered, release = fake_bot(), asyncio.Event(), asyncio.Event()
                    call = self._guarded_poll_call(bot, name="after-stop-" + change)
                    async def stop(*args, **kwargs):
                        entered.set(); await release.wait()
                    bot.stop_poll.side_effect = stop
                    with patch("bot.replacement.refresh_admin_reports", new=AsyncMock(return_value=True)):
                        task = asyncio.create_task(call)
                        await asyncio.wait_for(entered.wait(), 2)
                        if change == "chat":
                            self.r.set_group_chat(1001, "sound", -100777, enabled=True)
                        elif change == "thread":
                            self.r.set_group_thread(1001, "sound", -100555, 20)
                        else:
                            self.r.set_replacement("sound", "2027-01-03", self.tasks["sound"],
                                                   "Ivan", "Later", 444, "", "admin", 1001)
                        release.set()
                        await asyncio.wait_for(task, 2)
                    self.assertFalse(any(call.args[0] < 0 for call in bot.send_message.await_args_list))
                    if change == "assignment":
                        bot.send_message.assert_not_awaited()
                    self.assertEqual(self.r.pending_replacement_notices(), [])
                asyncio.run(run())

    def test_revoked_admin_gets_only_their_own_substitute_notice(self):
        self.r.add_service_admin(1001, "sound", 333)
        async def run():
            bot, entered, release = fake_bot(), asyncio.Event(), asyncio.Event()
            async def stop(*args, **kwargs):
                entered.set(); await release.wait()
            bot.stop_poll.side_effect = stop
            with patch("bot.replacement.refresh_admin_reports", new=AsyncMock(return_value=True)):
                task = asyncio.create_task(self._guarded_poll_call(bot))
                await asyncio.wait_for(entered.wait(), 2)
                self.r.remove_service_admin(1001, "sound", 333)
                release.set()
                await asyncio.wait_for(task, 2)
            received = [call.args[1] for call in bot.send_message.await_args_list if call.args[0] == 333]
            self.assertEqual(len(received), 1)
            self.assertIn("Вы назначены", received[0])
        asyncio.run(run())

    def test_stale_notice_is_not_retried_to_revoked_admin(self):
        from bot.replacement import _notice, deliver_replacement_notices
        self.r.add_service_admin(1001, "sound", 222)
        notice = _notice("sound", 222, "stale request", "админы")
        with self.r._connection(notify=False) as connection:
            self.r._record_replacement_notices(connection, [notice])
        self.r.remove_service_admin(1001, "sound", 222)
        bot = fake_bot()
        asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
        bot.send_message.assert_not_awaited()
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_poll_stop_retry_survives_successful_notices(self):
        from bot.replacement import retry_replacement_poll_stops
        bot = fake_bot()
        bot.stop_poll.side_effect = RuntimeError("temporary error")
        asyncio.run(self._guarded_poll_call(bot))
        self.assertEqual(self.r.pending_replacement_notices(), [])
        self.assertEqual(len(self.r.pending_replacement_poll_stops()), 1)
        bot.stop_poll.side_effect = None
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            asyncio.run(retry_replacement_poll_stops(bot, ServiceRegistry(self.r.path), logging.getLogger("test")))
        self.assertEqual(bot.stop_poll.await_count, 2)
        self.assertEqual(self.r.pending_replacement_poll_stops(), [])

    def test_closed_poll_claim_preserves_stop_ack_and_failed_retry(self):
        from bot.replacement import stop_pending_replacement_poll, retry_replacement_poll_stops
        for guarded in (False, True):
            for failed in (False, True):
                with self.subTest(guarded=guarded, failed=failed):
                    poll_id = f"closed-{guarded}-{failed}"
                    bot = fake_bot()
                    call = self._guarded_poll_call(bot, name=poll_id)
                    if not guarded:
                        call.close()
                    self.assertTrue(self.r.close_replacement_poll(poll_id))
                    if failed:
                        bot.stop_poll.side_effect = RuntimeError("temporary error")
                    asyncio.run(stop_pending_replacement_poll(bot, self.r, poll_id, logging.getLogger("test")))
                    if guarded:
                        with patch("bot.replacement.refresh_admin_reports", new=AsyncMock(return_value=True)):
                            self.assertTrue(asyncio.run(call))
                    else:
                        self.assertTrue(self.r.claim_replacement_request(poll_id))
                    pending = self.r.pending_replacement_poll_stops(poll_id=poll_id)
                    self.assertEqual(len(pending), int(failed))
                    attempts = 1 + int(guarded and failed)
                    self.assertEqual(bot.stop_poll.await_count, attempts)
                    bot.stop_poll.side_effect = None
                    with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
                        asyncio.run(retry_replacement_poll_stops(bot, self.r, logging.getLogger("test")))
                    self.assertEqual(bot.stop_poll.await_count, attempts + int(failed))
                    self.assertEqual(self.r.pending_replacement_poll_stops(poll_id=poll_id), [])

    def test_poll_stop_ack_failure_does_not_report_committed_assignment_as_failed(self):
        import sqlite3
        bot = fake_bot()
        with patch.object(self.r, "complete_replacement_poll_stop", side_effect=sqlite3.OperationalError("ack failed")):
            self.assertTrue(asyncio.run(self._guarded_poll_call(bot)))
        self.assertTrue(self.r.get_replacement_poll("cleanup")["filled"])
        self.assertEqual(self.r.pending_replacement_notices(), [])
        self.assertEqual(len(self.r.pending_replacement_poll_stops()), 1)

    def test_poll_stop_already_closed_is_acknowledged(self):
        from bot.replacement import retry_replacement_poll_stops
        from aiogram.methods import StopPoll
        call = self._guarded_poll_call(fake_bot())
        call.close()  # Fixtures create the request; do not execute assignment.
        self.r.close_replacement_poll("cleanup")
        bot = fake_bot()
        bot.stop_poll.side_effect = TelegramBadRequest(method=StopPoll(chat_id=-10001, message_id=201),
                                                     message="Bad Request: poll has already been closed")
        asyncio.run(retry_replacement_poll_stops(bot, self.r, logging.getLogger("test")))
        self.assertEqual(self.r.pending_replacement_poll_stops(), [])

    def _plan_with_publication(self):
        plan = self.save("sound", "2027-01-03")
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        return self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                            chat_id=-100555, message_id=41)

    def test_superseded_post_survives_cancellation_and_is_cleaned_on_retry(self):
        plan = self._plan_with_publication()
        check = together_approval.check_plan(self.r, plan)
        bot = fake_bot()
        bot.send_message.return_value = SimpleNamespace(message_id=55)
        bot.pin_chat_message.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                               logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertEqual(self.r.get_schedule_plan("sound", "2027-01")["message_ids"], [55])
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound", superseded=True)], [41])
        bot.pin_chat_message.side_effect = None
        bot.send_message.return_value = SimpleNamespace(message_id=77)
        plan = self.r.get_schedule_plan("sound", "2027-01")
        check = together_approval.check_plan(self.r, plan)
        asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                         logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertIn(41, [call.args[1] for call in bot.delete_message.await_args_list])
        self.assertNotIn(77, [call.args[1] for call in bot.delete_message.await_args_list])
        self.assertEqual(self.r.list_schedule_cleanup("sound", superseded=True), [])

    def test_superseded_delete_failure_keeps_journal_and_does_not_block_update(self):
        plan = self._plan_with_publication()
        bot = fake_bot()
        bot.send_message.return_value = SimpleNamespace(message_id=55)
        bot.delete_message.side_effect = RuntimeError("network failure")
        check = together_approval.check_plan(self.r, plan)
        result = asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                             logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertTrue(result["publication_cleanup_failed"])
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound", superseded=True)], [41])
        plan = self.r.get_schedule_plan("sound", "2027-01")
        bot.send_message.return_value = SimpleNamespace(message_id=77)
        result = asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                             logging.getLogger("test"), 4096, expected_together=together_approval.check_plan(self.r, plan).revisions))
        self.assertEqual(result["message_ids"], [77])
        self.assertTrue(result["publication_cleanup_failed"])
        self.assertEqual({row["message_id"] for row in self.r.list_schedule_cleanup("sound", superseded=True)}, {41, 55})

    def test_former_chat_fragment_failure_does_not_block_current_publication(self):
        plan = self._plan_with_publication()
        self.r.retain_schedule_cleanup("sound", "2027-01", -100777, [66])
        bot = fake_bot()
        bot.send_message.return_value = SimpleNamespace(message_id=55)
        async def delete(chat, message_id):
            if chat == -100777:
                raise RuntimeError("no delete access to former chat")
        bot.delete_message.side_effect = delete
        check = together_approval.check_plan(self.r, plan)
        result = asyncio.run(schedule_plan.publish(
            bot, self.r, self.r.get_service("sound"), plan, 1001, logging.getLogger("test"),
            4096, expected_together=check.revisions))
        self.assertEqual(result["message_ids"], [55])
        self.assertFalse(result["publication_cleanup_failed"])
        self.assertNotIn((-100777, 66), [call.args for call in bot.delete_message.await_args_list])
        self.assertFalse(asyncio.run(schedule_plan.cleanup_former_fragments(
            bot, self.r, "sound", result["former_fragments"], logging.getLogger("test"))))
        bot.delete_message.assert_awaited_with(-100777, 66)
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound", superseded=False)], [66])
        bot.send_message.assert_awaited()

    def test_rebinding_back_does_not_bypass_rejected_fragment_in_target_chat(self):
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [50, 51])
        with self.r._connection(notify=False) as connection:
            connection.execute("INSERT INTO pending_schedule_cleanup "
                               "(service_id,month,chat_id,message_id,created_at,superseded) VALUES (?,?,?,?,?,1)",
                               ("sound", "2027-01", -100777, 60, "2027-01-01"))
        bot = fake_bot()
        async def delete(chat, message_id):
            self.r.set_group_chat(1001, "sound", -100777 if message_id == 50 else -100555, enabled=True)
            if message_id == 51:
                raise RuntimeError("fragment remains")
        bot.delete_message.side_effect = delete
        with self.assertRaises(schedule_plan.PublishedNotSaved) as caught:
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan,
                                               1001, logging.getLogger("test"), 4096))
        self.assertTrue(caught.exception.cleanup_pending)
        self.assertEqual(self.r.get_service("sound")["group_chat_id"], -100555)
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [51])
        bot.send_message.assert_not_awaited()

    def _max_after_failed_telegram_rollback(self, *, approved_only, preparation_failed=False):
        from tests.test_max_api import mock_max
        plan = self._plan_with_publication() if approved_only else self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        client, session, _ = mock_max()
        self.r.max_client = client
        code = self.r.issue_max_link_code(1001, "sound")
        self.r.redeem_max_link_code(code, -9001, "Команда")
        logger = logging.getLogger("test")
        asyncio.run(client.deliver(self.r, logger))
        session.request.reset_mock()
        bot = fake_bot()
        bot.send_message.side_effect = [SimpleNamespace(message_id=55), RuntimeError("second part failed")]
        bot.delete_message.side_effect = RuntimeError("delete failed")
        service = self.r.get_service("sound")
        with patch.object(schedule_plan, "_max_publication", wraps=schedule_plan._max_publication,
                          side_effect=RuntimeError("MAX unavailable") if preparation_failed else None):
            result = asyncio.run(schedule_plan.publish(
                bot, self.r, service, plan, 1001, logger, 32, approved_only=approved_only))
        self.assertTrue(result["telegram_failed"])
        self.assertTrue(result["fragment_cleanup_failed"])
        self.assertFalse(result["publication_cleanup_failed"])
        self.assertEqual(result["max_sent"], not preparation_failed)
        if preparation_failed:
            self.assertTrue(result["max_failed"])
            self.assertTrue(self.r.max_schedule_delivery_failed("sound", "2027-01", -9001))
            self.assertFalse(self.r.pending_max_messages("sound"))
            session.request.assert_not_called()
        else:
            session.request.assert_called_once()
            self.assertEqual(session.request.call_args.kwargs["params"]["chat_id"], "-9001")
            self.assertIn("Ivan", session.request.call_args.kwargs["json"]["text"])
        saved = self.r.get_schedule_plan("sound", "2027-01")
        self.assertEqual(saved["approved"], plan["slots"])
        self.assertEqual(saved["message_ids"], [41] if approved_only else [])
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [55])
        bot.delete_message.assert_awaited_once_with(-100555, 55)
        bot.send_message.reset_mock(side_effect=True)
        session.request.reset_mock()
        self.r.retain_schedule_cleanup("sound", "2027-01", -100777, [66])
        retry = asyncio.run(schedule_plan.publish(
            bot, self.r, service, saved, 1001, logger, 4096, approved_only=approved_only))
        self.assertTrue(retry["fragment_cleanup_failed"])
        self.assertTrue(retry["telegram_failed"])
        self.assertFalse(retry["telegram_sent"])
        self.assertFalse(retry["max_failed"])
        self.assertEqual(retry["max_sent"], preparation_failed)
        self.assertEqual(retry["max_unchanged"], not preparation_failed)
        if preparation_failed:
            session.request.assert_called_once()
            self.assertEqual(session.request.call_args.kwargs["params"]["chat_id"], "-9001")
            self.assertIn("Ivan", session.request.call_args.kwargs["json"]["text"])
        else:
            session.request.assert_not_called()
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        self.assertEqual(retry["message_ids"], saved["message_ids"])
        self.assertEqual([call.args for call in bot.delete_message.await_args_list], [(-100555, 55)] * 2)
        bot.delete_message.side_effect = None
        self.assertTrue(asyncio.run(schedule_plan.cleanup_former_fragments(
            bot, self.r, "sound", retry["former_fragments"], logger)))
        bot.delete_message.assert_awaited_with(-100777, 66)
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [55])
        session.request.reset_mock()
        recovered = asyncio.run(schedule_plan.publish(
            bot, self.r, service, self.r.get_schedule_plan("sound", "2027-01"),
            1001, logger, 4096, approved_only=True))
        self.assertTrue(recovered["telegram_sent"])
        self.assertFalse(recovered["fragment_cleanup_failed"])
        self.assertEqual(self.r.list_schedule_cleanup("sound"), [])
        session.request.assert_not_called()

    def test_approval_keeps_max_fallback_after_failed_telegram_rollback(self):
        self._max_after_failed_telegram_rollback(approved_only=False)

    def test_repost_keeps_max_fallback_after_failed_telegram_rollback(self):
        self._max_after_failed_telegram_rollback(approved_only=True)

    def test_approval_retries_unqueued_max_while_telegram_cleanup_still_fails(self):
        self._max_after_failed_telegram_rollback(approved_only=False, preparation_failed=True)

    def test_repost_retries_unqueued_max_while_telegram_cleanup_still_fails(self):
        self._max_after_failed_telegram_rollback(approved_only=True, preparation_failed=True)

    def _blocked_max_approval(self, *, change_at_commit=False, already_approved=False, repost=False):
        from tests.test_max_api import mock_max

        self.r.set_member_together(1001, "sound", "Ivan")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.redeem_max_link_code(self.r.issue_max_link_code(1001, "sound"), -9001, "Команда")
        client, session, _ = mock_max()
        self.r.max_client = client
        logger = logging.getLogger("test")
        asyncio.run(client.deliver(self.r, logger))
        session.request.reset_mock()
        plan = self.save("sound", "2027-01-03")
        if already_approved:
            people = self.r.readiness_people("sound")
            plan = self.r.approve_schedule_plan(
                1001, "sound", "2027-01", plan["slots"], chat_id=None, message_id=None,
                approved_slot_days=schedule_plan.approved_slot_days(plan, people),
                approved_fixed_days=schedule_plan.approved_fixed_days(plan, people))
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])
        check = together_approval.check_plan(self.r, plan)
        self.assertIsNone(check.revisions["2027-01"])
        bot = fake_bot()
        task = self.tasks["sound"]

        def change():
            if already_approved:
                self.r.set_schedule_slots(1001, "sound", "2027-01", {"2027-01-03": {task: ["Other"]}})
            else:
                # The task changed even if both writes share a timestamp.
                with patch("bot.service_registry._utc_now", return_value=plan["updated_at"]):
                    self.r.set_service_task_day(1001, "sound", task, 1)

        async def delete(chat, message_id):
            if not change_at_commit:
                change()
            raise RuntimeError("fragment remains")

        bot.delete_message.side_effect = delete
        method = "save_schedule_publication" if already_approved else "approve_schedule_plan"
        save = getattr(self.r, method)

        def commit(*args, **kwargs):
            if change_at_commit:
                change()
            return save(*args, **kwargs)

        with patch.object(self.r, method, side_effect=commit) as write:
            attempt = schedule_plan.publish(
                bot, self.r, self.r.get_service("sound"), plan, 1001, logger, 4096,
                approved_only=repost, expected_together=None if repost else check.revisions)
            if repost:
                self.assertTrue(asyncio.run(attempt)["max_sent"])
                session.request.assert_called_once()
                self.assertEqual(session.request.call_args.kwargs["params"]["chat_id"], "-9001")
                self.assertIn("Ivan", session.request.call_args.kwargs["json"]["text"])
                self.assertNotIn("Other", session.request.call_args.kwargs["json"]["text"])
            else:
                with self.assertRaisesRegex(ValueError, "предпросмотр") as caught:
                    asyncio.run(attempt)
                self.assertIn("Не удалось убрать части неутверждённого графика. Сообщите суперадмину.",
                              str(caught.exception))
                self.assertEqual(write.call_count, int(change_at_commit))
                session.request.assert_not_called()
                self.assertIsNone(self.r.max_schedule_publication("sound", "2027-01"))
                self.assertFalse(self.r.pending_max_messages("sound"))
        current = self.r.get_schedule_plan("sound", "2027-01")
        self.assertEqual(current["approved"], plan["approved"])
        if already_approved:
            self.assertEqual(current["slots"]["2027-01-03"][task], ["Other"])
        else:
            self.assertEqual(current["tasks"][0]["day"], 1)
            self.assertEqual(current["updated_at"], plan["updated_at"])
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [55])
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()

    def test_max_approval_rejects_task_day_change_during_cleanup_without_pairs(self):
        self._blocked_max_approval()

    def test_max_approval_rechecks_task_day_under_write_lock_without_pairs(self):
        self._blocked_max_approval(change_at_commit=True)

    def test_max_same_approval_rechecks_draft_under_write_lock(self):
        self._blocked_max_approval(change_at_commit=True, already_approved=True)

    def test_max_repost_uses_approved_snapshot_when_working_copy_changes(self):
        self._blocked_max_approval(already_approved=True, repost=True)

    def test_telegram_only_rechecks_unpaired_draft_after_cleanup(self):
        self.r.set_member_together(1001, "sound", "Ivan")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        for failed in (False, True):
            with self.subTest(failed=failed):
                self.r.set_service_task_day(1001, "sound", self.tasks["sound"], 0)
                plan = self.save("sound", "2027-01-03")
                self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])

                async def delete(chat, message_id):
                    self.r.set_service_task_day(1001, "sound", self.tasks["sound"], 1)
                    if failed:
                        raise RuntimeError("fragment remains")

                bot.delete_message.side_effect = delete
                with self.assertRaisesRegex(ValueError, "предпросмотр") as caught:
                    asyncio.run(schedule_plan.publish(
                        bot, self.r, self.r.get_service("sound"), plan, 1001, logging.getLogger("test"), 4096,
                        expected_together=together_approval.check_plan(self.r, plan).revisions))
                self.assertEqual("Сообщите суперадмину" in str(caught.exception), failed)
                self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")],
                                 [55] if failed else [])
                self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
                bot.send_message.assert_not_awaited()

    def test_telegram_repost_ignores_draft_edit_during_cleanup(self):
        plan = self._plan_with_publication()
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])
        bot = fake_bot()

        async def delete(chat, message_id):
            self.r.set_schedule_slots(1001, "sound", "2027-01", {
                "2027-01-03": {self.tasks["sound"]: ["Other"]},
            })

        bot.delete_message.side_effect = delete
        result = asyncio.run(schedule_plan.publish(
            bot, self.r, self.r.get_service("sound"), plan, 1001, logging.getLogger("test"), 4096,
            approved_only=True))
        self.assertTrue(result["telegram_sent"])
        self.assertEqual(result["approved"], plan["approved"])
        self.assertNotEqual(result["approved"], result["slots"])
        bot.edit_message_text.assert_awaited_once()
        self.assertIn("Ivan", bot.edit_message_text.await_args.args[0])
        self.assertNotIn("Other", bot.edit_message_text.await_args.args[0])
        bot.send_message.assert_not_awaited()

    def _personal_day_during_publication(self, *, new_day, telegram_sent=False, fixed_task=False):
        from tests.test_max_api import mock_max

        self.r.set_member_together(1001, "sound", "Ivan")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        task = self.tasks["sound"]
        if not fixed_task:
            self.r.set_service_task_day(1001, "sound", task, None)
        self.r.redeem_max_link_code(self.r.issue_max_link_code(1001, "sound"), -9001, "Команда")
        client, session, _ = mock_max()
        self.r.max_client = client
        logger = logging.getLogger("test")
        asyncio.run(client.deliver(self.r, logger))
        session.request.reset_mock()
        plan = self.save("sound", "2027-01-03")
        bot = fake_bot()

        async def send(*args, **kwargs):
            self.r.set_service_member_day(1001, "sound", "Ivan", new_day)
            if telegram_sent:
                return SimpleNamespace(message_id=55)
            raise RuntimeError("Telegram unavailable")

        bot.send_message.side_effect = send
        attempt = schedule_plan.publish(
            bot, self.r, self.r.get_service("sound"), plan, 1001, logger, 4096,
            expected_together=together_approval.check_plan(self.r, plan).revisions)
        if fixed_task:
            self.assertTrue(asyncio.run(attempt)["max_sent"])
            session.request.assert_called_once()
            self.assertEqual(session.request.call_args.kwargs["params"]["chat_id"], "-9001")
        else:
            with self.assertRaisesRegex(ValueError, "предпросмотр") as caught:
                asyncio.run(attempt)
            self.assertNotIn("Сообщите суперадмину", str(caught.exception))
            self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
            self.assertIsNone(self.r.max_schedule_publication("sound", "2027-01"))
            self.assertFalse(self.r.pending_max_messages("sound"))
            session.request.assert_not_called()
        bot.send_message.assert_awaited_once()
        if telegram_sent:
            bot.delete_message.assert_awaited_once_with(-100555, 55)
        else:
            bot.delete_message.assert_not_awaited()
        self.assertEqual(self.r.list_schedule_cleanup("sound"), [])

    def test_max_fallback_rejects_changed_personal_day(self):
        self._personal_day_during_publication(new_day=-1)

    def test_max_fallback_rejects_new_fixed_sunday_even_when_offset_stays_zero(self):
        self._personal_day_during_publication(new_day=0)

    def test_max_fallback_accepts_personal_day_masked_by_task_day(self):
        self._personal_day_during_publication(new_day=-1, fixed_task=True)

    def test_telegram_post_is_rolled_back_when_personal_day_changes_during_send(self):
        self._personal_day_during_publication(new_day=-1, telegram_sent=True)

    def test_blocked_telegram_cleanup_rechecks_access_together_and_max_target(self):
        self.r.add_service_admin(1001, "sound", 501)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.redeem_max_link_code(self.r.issue_max_link_code(1001, "sound"), -9001, "Команда")
        self.save("kitchen", "2027-01-03", approved=True)
        plan = self.save("sound", "2027-01-03")
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])
        service = self.r.get_service("sound")
        bot = fake_bot()

        def rebind():
            self.r.redeem_max_link_code(self.r.issue_max_link_code(1001, "sound"), -9002, "Новый чат")
            token = self.r.pending_max_link(1001, "sound")["digest"][:12]
            self.r.confirm_max_link(1001, "sound", token)

        for actor, change, error in (
            (501, lambda: self.r.remove_service_admin(1001, "sound", 501), PermissionError),
            (1001, lambda: self.save("kitchen", "2027-01-10", approved=True), StaleTogetherConfirmation),
            (1001, rebind, ValueError),
        ):
            async def delete(chat, message_id):
                change()
                raise RuntimeError("fragment remains")

            bot.delete_message.side_effect = delete
            check = together_approval.check_plan(self.r, plan)
            with self.subTest(error=error), self.assertRaises(error):
                asyncio.run(schedule_plan.publish(
                    bot, self.r, service, plan, actor, logging.getLogger("test"), 4096,
                    expected_together=check.revisions))
            self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
            self.assertIsNone(self.r.max_schedule_publication("sound", "2027-01"))
            self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [55])
        self.assertEqual(self.r.get_service("sound")["max_chat_id"], -9002)
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()

    def _failed_range_report_refresh(self):
        from bot.replacement import assign_replacement
        sunday, original = "2027-01-03", "2027-01-04"
        task = self.tasks["sound"]
        slots = {sunday: {task: ["Ivan"]}}
        self.r.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday],
            tasks=[{"name": task, "needed": 1, "max": 1, "window": [1, 2], "default_day": 1}],
            slots=slots, last_served={},
        )
        def approve(offset):
            days = {sunday: {task: {"Ivan": offset}}}
            self.r.approve_schedule_plan(1001, "sound", sunday[:7], slots, chat_id=None, message_id=None,
                                         approved_slot_days=days, approved_fixed_days=days)
        approve(1)
        report_key = sunday + "#range"
        self.r.save_admin_report("sound", report_key, 1001, 5,
                                 {original: {task: {"names": ["Ivan"]}}}, source_sunday=sunday)
        bot = fake_bot()
        bot.edit_message_text.side_effect = RuntimeError("network")
        self.assertTrue(asyncio.run(assign_replacement(
            bot, self.r, self.r.get_service("sound"), date.fromisoformat(original), task, "Ivan",
            {"name": "Other", "telegram_id": 333}, source="admin", actor_id=1001,
            admin_actor_id=1001, logger=Mock(), report_limit=4096, expect_current=True,
        )))
        pending, = self.r.pending_replacement_notices()
        self.assertEqual(pending["replacement"]["source_sunday"], sunday)
        bot.edit_message_text.assert_awaited_once()
        self.assertIn("Other", bot.edit_message_text.await_args.args[0])
        return sunday, report_key, approve

    def _retry_range_report(self):
        from bot.replacement import deliver_replacement_notices
        bot = fake_bot()
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            asyncio.run(deliver_replacement_notices(bot, ServiceRegistry(self.r.path), Mock()))
        bot.send_message.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
        return bot

    def test_cancelled_approval_retires_range_tracking_and_completes_notice(self):
        sunday, key, _ = self._failed_range_report_refresh()
        self.r.cancel_schedule_approval("sound", sunday[:7])
        self._retry_range_report().edit_message_text.assert_not_awaited()
        self.assertEqual(self.r.list_admin_reports("sound", key), [])
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def _overlap_direct_refreshes(self, change_approval):
        from bot.admin_report import refresh_admin_reports
        self.assertEqual(self.r.pending_replacement_notices(), [])
        bot = fake_bot()

        async def run():
            editing, release = asyncio.Event(), asyncio.Event()
            async def edit(*args, **kwargs):
                editing.set()
                await release.wait()
            bot.edit_message_text.side_effect = edit
            async def refresh():
                return await refresh_admin_reports(
                    bot, self.r, "sound", date(2027, 1, 4), 1001, Mock(), 4096, task=self.tasks["sound"])
            first = asyncio.create_task(refresh())
            await asyncio.wait_for(editing.wait(), 2)
            second = asyncio.create_task(refresh())
            await asyncio.sleep(0)  # The second refresh found the week and now waits for the first.
            self.assertFalse(second.done())
            change_approval()
            release.set()
            self.assertTrue(await first)
            self.assertTrue(await second)
        asyncio.run(run())
        bot.edit_message_text.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    def test_direct_range_refresh_retires_approval_cancelled_while_waiting_for_lock(self):
        sunday, key, _ = self._failed_range_report_refresh()
        self._retry_range_report()
        self._overlap_direct_refreshes(lambda: self.r.cancel_schedule_approval("sound", sunday[:7]))
        self.assertEqual(self.r.list_admin_reports("sound", key), [])

    def test_direct_ordinary_refresh_retires_approved_day_moved_while_waiting_for_lock(self):
        sunday, original = "2027-01-03", "2027-01-04"
        task = self.tasks["sound"]
        self.r.set_service_task_day(1001, "sound", task, 1)
        self.save("sound", sunday, approved=True)
        self.r.save_admin_report("sound", original, 1001, 5, {task: {"names": ["Ivan"]}},
                                 source_sunday=sunday, approved_ordinary=True)
        self._overlap_direct_refreshes(lambda: self.r.set_service_task_day(1001, "sound", task, 2))
        self.assertEqual(self.r.list_admin_reports("sound", original), [])

    def test_reapproval_as_ordinary_week_retires_only_the_range_report(self):
        sunday, key, _ = self._failed_range_report_refresh()
        plan = self.save("sound", sunday, approved=True)
        self.assertIn(sunday, plan["approved"])
        self.assertIsNone(schedule_plan.approved_range_window(self.r, "sound", date.fromisoformat(sunday)))
        self.r.save_admin_report("sound", sunday, 1001, 8, {self.tasks["sound"]: {"names": ["Ivan"]}})
        self._retry_range_report().edit_message_text.assert_not_awaited()
        self.assertEqual(self.r.list_admin_reports("sound", key), [])
        self.assertEqual(self.r.list_admin_reports("sound", sunday)[0]["message_id"], 8)
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_reapproval_without_original_week_retires_only_that_range(self):
        sunday, key, _ = self._failed_range_report_refresh()
        other = "2027-01-10"
        slots = {other: {self.tasks["sound"]: ["Ivan"]}}
        self.r.approve_schedule_plan(1001, "sound", sunday[:7], slots, chat_id=None, message_id=None)
        self.r.save_admin_report("sound", other + "#range", 1001, 8, {}, source_sunday=other)
        self._retry_range_report().edit_message_text.assert_not_awaited()
        self.assertEqual(self.r.list_admin_reports("sound", key), [])
        self.assertEqual(self.r.list_admin_reports("sound", other + "#range")[0]["message_id"], 8)
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_empty_approved_range_edits_existing_week_report(self):
        sunday, key, _ = self._failed_range_report_refresh()
        self.r.approve_schedule_plan(1001, "sound", sunday[:7], {sunday: {self.tasks["sound"]: []}},
                                     chat_id=None, message_id=None)
        bot = self._retry_range_report()
        bot.edit_message_text.assert_awaited_once()
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 5)
        self.assertIn("нет назначений", bot.edit_message_text.await_args.args[0])
        self.assertEqual(self.r.list_admin_reports("sound", key)[0]["message_id"], 5)
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_missing_or_unreadable_snapshot_of_approved_week_keeps_report_for_retry(self):
        import sqlite3
        _, key, _ = self._failed_range_report_refresh()
        for error in (None, sqlite3.OperationalError("locked")):
            with self.subTest(error=error), patch.object(
                schedule_plan, "approved_range_week", return_value=None, side_effect=error,
            ):
                self._retry_range_report().edit_message_text.assert_not_awaited()
                self.assertEqual(self.r.list_admin_reports("sound", key)[0]["message_id"], 5)
                self.assertEqual(len(self.r.pending_replacement_notices()), 1)
        self._retry_range_report().edit_message_text.assert_awaited_once()
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def test_queued_range_report_follows_reapproved_task_to_new_date(self):
        _, report_key, approve = self._failed_range_report_refresh()
        original, moved = "2027-01-04", "2027-01-05"
        approve(2)
        bot = self._retry_range_report()
        bot.edit_message_text.assert_awaited_once()
        text = bot.edit_message_text.await_args.args[0]
        self.assertIn("05.01", text)
        self.assertIn("Ivan", text)
        self.assertNotIn("Other", text)
        saved = self.r.list_admin_reports("sound", report_key)[0]["assignments"]
        self.assertEqual(saved[moved][self.tasks["sound"]]["names"], ["Ivan"])
        self.assertNotIn(original, saved)
        self.assertEqual(self.r.pending_replacement_notices(), [])

    def _retry_shifted_date_report(self, *, moved):
        from bot.replacement import assign_replacement, deliver_replacement_notices
        sunday, original = "2027-01-03", "2027-01-04"
        task = self.tasks["sound"]
        self.r.set_service_task_day(1001, "sound", task, 1)
        self.save("sound", sunday, approved=True)
        self.r.save_admin_report("sound", original, 1001, 5, {task: {"names": ["Ivan"]}},
                                 source_sunday=sunday, approved_ordinary=True)
        bot = fake_bot()
        bot.edit_message_text.side_effect = RuntimeError("network")
        asyncio.run(assign_replacement(
            bot, self.r, self.r.get_service("sound"), date.fromisoformat(original), task, "Ivan",
            {"name": "Other", "telegram_id": 333}, source="admin", actor_id=1001,
            admin_actor_id=1001, logger=Mock(), report_limit=4096, expect_current=True,
        ))
        pending, = self.r.pending_replacement_notices()
        self.assertEqual(pending["replacement"]["source_sunday"], sunday)
        self.assertIn("Other", bot.edit_message_text.await_args.args[0])
        if moved:
            self.r.set_service_task_day(1001, "sound", task, 2)
        else:
            self.r.approve_schedule_plan(1001, "sound", sunday[:7], {sunday: {task: []}},
                                         chat_id=None, message_id=None)
        bot = fake_bot()
        reopened = ServiceRegistry(self.r.path)
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            asyncio.run(deliver_replacement_notices(bot, reopened, Mock()))
        self.assertEqual(reopened.pending_replacement_notices(), [])
        bot.send_message.assert_not_awaited()
        bot.delete_message.assert_not_awaited()
        return bot, reopened.list_admin_reports("sound", original)

    def test_moved_date_report_is_retired_without_sending_an_empty_schedule(self):
        bot, reports = self._retry_shifted_date_report(moved=True)
        bot.edit_message_text.assert_not_awaited()
        self.assertEqual(reports, [])

    def test_still_approved_empty_shifted_date_keeps_report_and_clears_old_names(self):
        bot, reports = self._retry_shifted_date_report(moved=False)
        bot.edit_message_text.assert_awaited_once()
        self.assertIn("нет назначений", bot.edit_message_text.await_args.args[0])
        self.assertEqual(reports, [{"admin_id": 1001, "message_id": 5, "assignments": {}}])

    def _pending_report_id(self):
        self.r.save_admin_report("sound", "2027-01-03", 1001, 5, {self.tasks["sound"]: {"names": ["Ivan"]}})
        bot = fake_bot()
        bot.stop_poll.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(self._guarded_poll_call(bot))
        return next(row["id"] for row in self.r.pending_replacement_notices() if row["recipient_role"] == "report_refresh")

    def test_slow_report_resend_persists_id_before_retry_and_shutdown(self):
        from bot.admin_report import pending_report_sends, refresh_admin_reports
        from bot.app import _drain_shutdown_work
        from bot.replacement import deliver_replacement_notices
        notice_id = self._pending_report_id()
        reopened = ServiceRegistry(self.r.path)
        bot = fake_bot()
        bot.edit_message_text.side_effect = RuntimeError("message to edit not found")

        async def run():
            release = asyncio.Event()
            async def accepted(*args, **kwargs):
                await release.wait()
                return SimpleNamespace(message_id=91)
            bot.send_message.side_effect = accepted
            async def retry():
                return await deliver_replacement_notices(bot, reopened, Mock(), ids=[notice_id], stop_polls=False)
            with patch("bot.admin_report._REPORT_OPERATION_TIMEOUT", 0.05):
                self.assertTrue(await asyncio.wait_for(retry(), 2))
            self.assertTrue(pending_report_sends())
            self.assertFalse(await refresh_admin_reports(
                bot, self.r, "sound", date(2027, 1, 3), 1001, Mock(), 4096))
            self.assertTrue(await retry())
            bot.edit_message_text.assert_awaited_once()
            bot.send_message.assert_awaited_once()
            shutdown = asyncio.create_task(_drain_shutdown_work(
                SimpleNamespace(), [], set(), Mock(), deadline=asyncio.get_running_loop().time() + 2))
            await asyncio.sleep(0.01)
            self.assertFalse(shutdown.done())
            release.set()
            await shutdown
            self.assertFalse(pending_report_sends())
            self.assertEqual(self.r.list_admin_reports("sound", "2027-01-03")[0]["message_id"], 91)
            self.assertTrue(self.r.pending_replacement_notices(ids=[notice_id]))
            bot.edit_message_text.reset_mock(side_effect=True)
            self.assertEqual(await retry(), [])
            bot.edit_message_text.assert_awaited_once()
            self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 91)
            bot.send_message.assert_awaited_once()
            self.assertFalse(self.r.pending_replacement_notices(ids=[notice_id]))

        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            asyncio.run(run())

    def test_queued_report_lock_timeout_defers_only_that_notice(self):
        from bot.admin_report import refresh_admin_reports
        from bot.replacement import _notice, deliver_replacement_notices
        notice_id = self._pending_report_id()
        later = _notice("sound", 1001, "later", "admin")
        with self.r._connection(notify=False) as connection:
            self.r._record_replacement_notices(connection, [later])
        ids = [notice_id, later["id"]]
        bot = fake_bot()

        async def run():
            editing, release = asyncio.Event(), asyncio.Event()
            async def edit(*args, **kwargs):
                editing.set()
                await release.wait()
            bot.edit_message_text.side_effect = edit
            direct = asyncio.create_task(refresh_admin_reports(
                bot, self.r, "sound", date(2027, 1, 3), 1001, Mock(), 4096))
            await asyncio.wait_for(editing.wait(), 2)
            try:
                with patch("bot.admin_report._REPORT_OPERATION_TIMEOUT", 0.05):
                    self.assertTrue(await asyncio.wait_for(deliver_replacement_notices(
                        bot, self.r, Mock(), ids=ids, stop_polls=False), 2))
                bot.send_message.assert_awaited_once_with(1001, "later", parse_mode=None)
                self.assertEqual([row["id"] for row in self.r.pending_replacement_notices(ids=ids)], [notice_id])
                self.assertFalse(self.r.pending_replacement_notices(ids=ids, due_only=True))
            finally:
                release.set()
                self.assertTrue(await direct)
            with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
                self.assertEqual(await deliver_replacement_notices(bot, self.r, Mock(), ids=ids, stop_polls=False), [])
            self.assertFalse(self.r.pending_replacement_notices(ids=ids))
        asyncio.run(run())

    def test_queued_report_uses_independent_deadlines_per_telegram_operation(self):
        from bot.replacement import deliver_replacement_notices
        for admin in (501, 502):
            self.r.add_service_admin(1001, "sound", admin)
            self.r.save_admin_report("sound", "2027-01-03", admin, 5, {self.tasks["sound"]: {"names": ["Ivan"]}})
        bot = fake_bot()
        bot.stop_poll.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(self._guarded_poll_call(bot))
        notice = next(row for row in self.r.pending_replacement_notices() if row["recipient_role"] == "report_refresh")
        elapsed, deadlines = 0, []
        async def edit(*args, **kwargs):
            nonlocal elapsed
            elapsed += 6
            if kwargs["chat_id"] == 502:
                raise RuntimeError("message to edit not found")
        async def send(*args, **kwargs):
            nonlocal elapsed
            elapsed += 6
            return SimpleNamespace(message_id=7)
        async def timed(operation, *, timeout):
            start = elapsed
            try:
                return await operation
            finally:
                deadlines.append((timeout, elapsed - start))
                if elapsed - start > timeout:
                    raise asyncio.TimeoutError
        bot.edit_message_text.side_effect = edit
        bot.send_message.side_effect = send
        with patch("bot.replacement.asyncio.wait_for", side_effect=timed):
            failed = asyncio.run(deliver_replacement_notices(
                bot, self.r, Mock(), ids=[notice["id"]], stop_polls=False))
        self.assertEqual(failed, [])
        # Week and date locks, two edits, resend.
        self.assertEqual(deadlines, [(10, 0), (10, 0), (10, 6), (10, 6), (10, 6)])
        self.assertEqual([call.kwargs["chat_id"] for call in bot.edit_message_text.await_args_list], [501, 502])
        self.assertEqual(bot.send_message.await_args.args[0], 502)
        self.assertEqual(self.r.pending_replacement_notices(ids=[notice["id"]]), [])

    def _retry_report_after_legacy_replacement(self, approved_names):
        from bot.replacement import assign_replacement, deliver_replacement_notices
        task = self.tasks["sound"]
        day = "2027-01-03"
        # A stored report week alone does not prove that the replacement
        # already belonged to an approved schedule.
        self.r.save_admin_report("sound", day, 1001, 5, {task: {"names": ["Ivan"]}},
                                 source_sunday=day if approved_names is None else None)
        bot = fake_bot()
        bot.edit_message_text.side_effect = RuntimeError("network")
        self.assertTrue(asyncio.run(assign_replacement(
            bot, self.r, self.r.get_service("sound"), date.fromisoformat(day), task, "Ivan",
            {"name": "Other", "telegram_id": 333}, source="admin", actor_id=1001,
            admin_actor_id=1001, logger=Mock(), report_limit=4096, expect_current=True,
        )))
        pending, = self.r.pending_replacement_notices()
        self.assertEqual(pending["recipient_role"], "report_refresh")
        self.assertIsNone(pending["replacement"]["source_sunday"])
        self.assertIn("Other", bot.edit_message_text.await_args.args[0])
        if approved_names is not None:
            self.r.bind_service_member(1001, "sound", "Latest", 444, tasks=[task])
            self.save("sound", day, name="Latest")
            self.r.approve_schedule_plan(1001, "sound", day[:7], {day: {task: approved_names}},
                                         chat_id=None, message_id=None)
        bot.edit_message_text.reset_mock(side_effect=True)
        reopened = ServiceRegistry(self.r.path)
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            asyncio.run(deliver_replacement_notices(bot, reopened, Mock()))
        bot.edit_message_text.assert_awaited_once()
        self.assertEqual(reopened.pending_replacement_notices(), [])
        text = bot.edit_message_text.await_args.args[0]
        self.assertNotIn("Ivan", text)
        return text

    def test_legacy_report_retry_keeps_excel_assignment_with_current_replacement(self):
        self.assertIn("Other", self._retry_report_after_legacy_replacement(None))

    def test_legacy_report_retry_uses_first_approval(self):
        text = self._retry_report_after_legacy_replacement(["Latest"])
        self.assertIn("Latest", text)
        self.assertNotIn("Other", text)

    def test_legacy_report_retry_clears_names_for_empty_first_approval(self):
        text = self._retry_report_after_legacy_replacement([])
        self.assertIn("нет назначений", text)
        self.assertNotIn("Other", text)

    def test_report_retry_rebuilds_ordinary_assignments_after_reapproval(self):
        from bot.replacement import deliver_replacement_notices
        task = self.tasks["sound"]
        day = "2027-01-03"
        self.r.save_admin_report("sound", day, 1001, 5, {task: {"names": ["Ivan"]}}, source_sunday=day)
        bot = fake_bot()
        bot.stop_poll.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(self._guarded_poll_call(bot))
        self.r.bind_service_member(1001, "sound", "Latest", 444, tasks=[task])
        self.save("sound", day, approved=True, name="Latest")
        bot.stop_poll.side_effect = None
        reopened = ServiceRegistry(self.r.path)
        asyncio.run(deliver_replacement_notices(bot, reopened, logging.getLogger("test")))
        bot.edit_message_text.assert_awaited_once()
        text = bot.edit_message_text.await_args.args[0]
        self.assertIn("Latest", text)
        self.assertNotIn("Ivan", text)
        self.assertNotIn("Other", text)
        self.assertEqual(reopened.list_admin_reports("sound", day)[0]["assignments"][task]["names"], ["Latest"])
        self.assertEqual(reopened.pending_replacement_notices(), [])

    def test_report_refresh_survives_cancel_and_retries_current_assignments(self):
        from bot.replacement import deliver_replacement_notices
        bot = fake_bot()
        bot.stop_poll.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(self._guarded_poll_call(bot))
        reopened = ServiceRegistry(self.r.path)
        self.assertTrue(any(row.get("recipient_role") == "report_refresh"
                            for row in reopened.pending_replacement_notices()))
        bot.stop_poll.side_effect = None
        with patch("bot.replacement.refresh_admin_reports", new=AsyncMock(return_value=False)):
            asyncio.run(deliver_replacement_notices(bot, reopened, logging.getLogger("test")))
        pending = reopened.pending_replacement_notices()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["recipient_role"], "report_refresh")
        reopened.set_replacement("sound", "2027-01-03", self.tasks["sound"], "Ivan", "Latest", 222, "", "admin", 1001)
        observed = []
        async def refreshed(*args, **kwargs):
            observed.append(reopened.list_replacements("sound", "2027-01-03")[0]["new_name"])
            return True
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"), \
                patch("bot.replacement.refresh_admin_reports", side_effect=refreshed):
            asyncio.run(deliver_replacement_notices(bot, reopened, logging.getLogger("test")))
        self.assertEqual(observed, ["Latest"])
        self.assertEqual(reopened.pending_replacement_notices(), [])

    def test_superseded_journal_keeps_only_replaced_formats_atomically(self):
        plan = self._plan_with_publication()
        keep = {"format": "png", "chat_id": -100555, "message_ids": [42]}
        plan = self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                           chat_id=-100555, message_id=41, additional_publication=keep)
        def save():
            return self.r.save_schedule_publication(1001, "sound", plan, chat_id=-100555,
                                                    message_ids=[55], thread_id=None, target_thread_id=None,
                                                    baseline=schedule_plan.published_baseline(plan), additional_publication=keep)
        retain = self.r._retain_superseded_publications
        def fail_after_retirement(*args, **kwargs):
            retain(*args, **kwargs)
            self.assertIsNotNone(args[0].execute(
                "SELECT 1 FROM pending_schedule_cleanup WHERE message_id=41 AND superseded=1").fetchone())
            raise RuntimeError("rollback after retirement")
        with patch.object(self.r, "_retain_superseded_publications", side_effect=fail_after_retirement), self.assertRaises(RuntimeError):
            save()
        self.assertEqual(self.r.list_schedule_cleanup("sound", superseded=True), [])
        self.assertEqual(self.r.get_schedule_plan("sound", "2027-01")["message_ids"], [41])
        save()
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound", superseded=True)], [41])

    def test_shutdown_cancels_jobs_at_deadline_while_handler_cleanup_waits(self):
        from bot.app import _drain_shutdown_work
        async def run():
            cleaning, job_cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            async def handler():
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await release.wait()
            async def job():
                try:
                    await asyncio.Event().wait()
                finally:
                    job_cancelled.set()
                    await release.wait()
            h, j = asyncio.create_task(handler()), asyncio.create_task(job())
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 100
            call_at = loop.call_at
            cutoff = []
            def hold_cutoff(when, callback, *args, **kwargs):
                if when == deadline:
                    cutoff.append((callback, args))
                    return Mock()
                return call_at(when, callback, *args, **kwargs)
            with patch.object(loop, "call_at", side_effect=hold_cutoff), \
                    patch.object(j, "cancel", wraps=j.cancel) as cancel_job:
                task = asyncio.create_task(_drain_shutdown_work(
                    SimpleNamespace(_handle_update_tasks={h}), [], {j}, logging.getLogger("test"),
                    deadline=deadline, handler_timeout=0.01))
                try:
                    await asyncio.wait_for(cleaning.wait(), 2)
                    self.assertFalse(job_cancelled.is_set())
                    cancel_job.assert_not_called()
                    self.assertEqual(len(cutoff), 1)
                    callback, args = cutoff[0]
                    callback(*args)
                    await asyncio.wait_for(job_cancelled.wait(), 2)
                    cancel_job.assert_called_once()
                    self.assertFalse(task.done())
                finally:
                    release.set()
                    await asyncio.wait_for(task, 2)
        asyncio.run(run())

    def test_bot_topic_reset_preserves_general_retry_and_not_admin_rebindings(self):
        from bot.replacement import deliver_replacement_notices, _notice
        from aiogram.methods import SendMessage
        for change in ("recover", "admin", "chat_rebind", "admin_clear"):
            with self.subTest(change=change):
                self.r.set_group_chat(1001, "sound", -100555, enabled=True)
                self.r.set_group_thread(1001, "sound", -100555, 10)
                extra = _notice("sound", -100555, "earlier queued notice", "чат служения", group=True, thread_id=10)
                with self.r._connection(notify=False) as connection:
                    self.r._record_replacement_notices(connection, [extra])
                bot = fake_bot()
                async def sent(chat, *args, **kwargs):
                    if chat == -100555:
                        if kwargs.get("message_thread_id") == 10:
                            if change == "chat_rebind":
                                self.r.set_group_chat(1001, "sound", -100777, enabled=True)
                                self.r.set_group_thread(1001, "sound", -100777, 10)
                            elif change == "admin_clear":
                                self.r.set_group_thread(1001, "sound", -100555, None)
                            raise TelegramBadRequest(method=SendMessage(chat_id=chat, text="test"),
                                                     message="Bad Request: message thread not found")
                        raise RuntimeError("General temporarily unavailable")
                    return SimpleNamespace(message_id=55)
                bot.send_message.side_effect = sent
                with patch("bot.replacement.refresh_admin_reports", new=AsyncMock(return_value=True)):
                    asyncio.run(self._guarded_poll_call(bot, name="topic-" + change))
                if change == "chat_rebind":
                    self.assertEqual(self.r.get_service("sound")["group_thread_id"], 10)
                elif change == "admin_clear":
                    self.assertIsNone(self.r.get_service("sound")["group_thread_id"])
                else:
                    pending = [row for row in self.r.pending_replacement_notices() if row["group"]]
                    self.assertEqual(len(pending), 2)
                    self.assertTrue(all(row["thread_id"] is None for row in pending))
                    if change == "admin":
                        self.r.set_group_thread(1001, "sound", -100555, 20)
                bot.send_message.reset_mock(side_effect=True)
                with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
                    asyncio.run(deliver_replacement_notices(bot, self.r, logging.getLogger("test")))
                self.assertEqual(bot.send_message.await_count, 2 if change == "recover" else 0)
                self.assertEqual(self.r.pending_replacement_notices(), [])

    def _plan_with_retired_post(self):
        plan = self._plan_with_publication()
        return self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                            chat_id=-100555, message_id=55)

    def test_retirement_read_failure_skips_delete_and_does_not_block_publication(self):
        import sqlite3
        plan = self._plan_with_retired_post()
        check = together_approval.check_plan(self.r, plan)
        original, calls, events = self.r.get_schedule_plan, [], []
        def read(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                raise sqlite3.OperationalError("transient retirement read failure")
            return original(*args, **kwargs)
        bot = fake_bot()
        async def sent(*args, **kwargs):
            events.append("send")
            return SimpleNamespace(message_id=77)
        async def delete(*args):
            events.append("delete")
        bot.send_message.side_effect, bot.delete_message.side_effect = sent, delete
        with patch.object(self.r, "get_schedule_plan", side_effect=read):
            result = asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan,
                                 1001, logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertEqual(result["message_ids"], [77])
        self.assertEqual(events[0], "send")
        self.assertEqual(self.r.list_schedule_cleanup("sound", superseded=True), [])

    def test_retirement_current_reference_ack_failure_keeps_row_without_delete(self):
        import sqlite3
        plan = self._plan_with_publication()
        with self.r._connection(notify=False) as connection:
            connection.execute("INSERT INTO pending_schedule_cleanup "
                               "(service_id,month,chat_id,message_id,created_at,superseded) VALUES (?,?,?,?,?,1)",
                               ("sound", "2027-01", -100555, 41, "2027-01-01"))
        bot = fake_bot()
        with patch.object(self.r, "complete_schedule_cleanup", side_effect=sqlite3.OperationalError("ack failed")), \
                self.assertRaises(schedule_plan.PublishedNotSaved):
            asyncio.run(schedule_plan._remove_pending_publications(bot, self.r, "sound", "2027-01",
                                                                  logging.getLogger("test"), superseded=True))
        bot.delete_message.assert_not_awaited()
        self.assertEqual(len(self.r.list_schedule_cleanup("sound", superseded=True)), 1)

    def test_retirement_keeps_former_chat_archives_but_cleans_unapproved_parts(self):
        plan = self._plan_with_publication()
        self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                      chat_id=-100555, message_id=40, message_ids=[40, 41])
        self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                      chat_id=-100555, message_id=55)
        bot = fake_bot()
        async def deleted(chat, message_id):
            if message_id == 40:
                self.r.set_group_chat(1001, "sound", -100777, enabled=True)
        bot.delete_message.side_effect = deleted
        asyncio.run(schedule_plan._remove_pending_publications(bot, self.r, "sound", "2027-01",
                                                              logging.getLogger("test"), superseded=True))
        self.assertEqual([call.args[1] for call in bot.delete_message.await_args_list], [40])
        asyncio.run(schedule_plan._remove_pending_publications(bot, self.r, "sound", "2027-01",
                                                              logging.getLogger("test"), superseded=True))
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound", superseded=True)], [41])
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [66])
        asyncio.run(schedule_plan._remove_pending_publications(bot, self.r, "sound", "2027-01", logging.getLogger("test")))
        self.assertEqual([call.args[1] for call in bot.delete_message.await_args_list], [40, 66])

    def test_publication_requires_new_preview_after_cleanup_changes_destination(self):
        plan = self._plan_with_retired_post()
        self.r.set_group_thread(1001, "sound", -100555, 10)
        service = self.r.get_service("sound")
        bot = fake_bot()
        async def deleted(*args):
            self.r.set_group_thread(1001, "sound", -100555, 20)
        bot.delete_message.side_effect = deleted
        with self.assertRaisesRegex(ValueError, "предпросмотр"):
            asyncio.run(schedule_plan.publish(bot, self.r, service, plan, 1001, logging.getLogger("test"),
                                             4096, expected_together=together_approval.check_plan(self.r, plan).revisions))
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        self.assertEqual(self.r.get_schedule_plan("sound", "2027-01")["message_ids"], [55])

    def test_publication_rechecks_actor_access_after_cleanup(self):
        plan = self._plan_with_retired_post()
        self.r.add_service_admin(1001, "sound", 501)
        bot = fake_bot()
        async def deleted(*args):
            self.r.remove_service_admin(1001, "sound", 501)
        bot.delete_message.side_effect = deleted
        with self.assertRaises(PermissionError):
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 501,
                                             logging.getLogger("test"), 4096,
                                             expected_together=together_approval.check_plan(self.r, plan).revisions))
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        self.assertEqual(self.r.get_schedule_plan("sound", "2027-01")["message_ids"], [55])

    def test_manual_requests_without_poll_never_queue_telegram_stop(self):
        from bot.replacement import finish_replacement
        from zoneinfo import ZoneInfo
        self.save("sound", "2027-01-03", approved=True)
        self.save("kitchen", "2027-01-03", approved=True)
        for poll_id in ("manual-public", "manual-guarded"):
            self.r.create_replacement_poll(poll_id, "sound", "2027-01-03", self.tasks["sound"],
                                           "Ivan", 111, 0, 0, 1001, "2027-01-02T00:00:00+00:00", status="closed")
        self.assertTrue(self.r.claim_replacement_request("manual-public"))
        check = together_approval.check_replacement(self.r, "sound", date(2027, 1, 3), self.tasks["sound"],
                                                     "Ivan", {"name": "Other", "telegram_id": 333})
        bot = fake_bot()
        self.assertTrue(asyncio.run(finish_replacement(
            bot, self.r, self.r.get_replacement_poll("manual-guarded"), {"name": "Other", "telegram_id": 333},
            source="admin", actor_id=1001, admin_actor_id=1001, tz=ZoneInfo("UTC"), logger=logging.getLogger("test"),
            report_limit=4096, expected_together=check.revisions)))
        bot.stop_poll.assert_not_awaited()
        self.assertEqual(self.r.pending_replacement_poll_stops(), [])

    def test_confirmation_failure_rolls_back_replacement_and_poll_claim(self):
        import sqlite3
        bot = fake_bot()
        call = self._guarded_poll_call(bot)
        with patch.object(self.r, "set_confirmation", side_effect=sqlite3.OperationalError("confirmation failed")), \
                self.assertRaises(sqlite3.OperationalError):
            asyncio.run(call)
        self.assertFalse(self.r.get_replacement_poll("cleanup")["filled"])
        self.assertEqual(self.r.get_replacement_poll("cleanup")["status"], "open")
        self.assertEqual(self.r.list_replacements("sound", "2027-01-03"), [])
        bot.stop_poll.assert_not_awaited()

    def test_cleanup_journal_is_consumed_atomically_by_approval_and_publication(self):
        plan = self.save("sound", "2027-01-03")
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])
        def approve():
            return self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                                chat_id=-100555, message_id=55)
        with patch.object(self.r, "_audit", side_effect=RuntimeError("transaction failed")), self.assertRaises(RuntimeError):
            approve()
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
        self.assertEqual(self.r.list_schedule_cleanup("sound")[0]["message_id"], 55)
        plan = approve()
        self.assertEqual(self.r.list_schedule_cleanup("sound"), [])
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [56, 57])
        def publish():
            return self.r.save_schedule_publication(1001, "sound", plan, chat_id=-100555,
                                                   message_ids=[56], thread_id=None, target_thread_id=None,
                                                   baseline=schedule_plan.published_baseline(plan),
                                                   additional_publication={"format": "png", "chat_id": -100555,
                                                                           "message_ids": [57]})
        with patch.object(self.r, "_audit", side_effect=RuntimeError("transaction failed")), self.assertRaises(RuntimeError):
            publish()
        self.assertEqual([r["message_id"] for r in self.r.list_schedule_cleanup("sound")], [56, 57])
        self.assertEqual(self.r.get_schedule_plan("sound", "2027-01")["message_ids"], [55])
        publish()
        self.assertEqual(self.r.list_schedule_cleanup("sound"), [])

    def test_both_approval_write_failures_leave_sent_ids_for_recovery(self):
        import sqlite3
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        with patch.object(self.r, "approve_schedule_plan", side_effect=sqlite3.OperationalError("write failed")), \
                self.assertRaises(schedule_plan.PublishedNotSaved):
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                               logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertEqual(self.r.list_schedule_cleanup("sound")[0]["message_id"], 11)
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
        bot.delete_message.assert_not_awaited()

    def test_rebound_chat_does_not_hide_failed_rollback_of_this_attempt(self):
        plan = self._plan_with_publication()
        check = together_approval.check_plan(self.r, plan)
        bot = fake_bot()
        async def change_chat_and_peer(*args, **kwargs):
            self.r.set_group_chat(1001, "sound", -100777, enabled=True)
            self.save("kitchen", "2027-01-10", approved=True)
            return SimpleNamespace(message_id=55)
        bot.send_message.side_effect = change_chat_and_peer
        bot.delete_message.side_effect = RuntimeError("no access")
        with self.assertRaises(schedule_plan.PublishedNotSaved) as caught:
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                               logging.getLogger("test"), 4096, expected_together=check.revisions))
        self.assertTrue(caught.exception.cleanup_pending)
        bot.delete_message.assert_awaited_once_with(-100555, 55)
        self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [55])

    def test_failed_journal_and_delete_recover_before_next_publication(self):
        import sqlite3
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        bot.send_message.return_value = SimpleNamespace(message_id=55)
        bot.delete_message.side_effect = RuntimeError("network")
        def publish(registry):
            return asyncio.run(schedule_plan.publish(
                bot, registry, registry.get_service("sound"), plan, 1001, logging.getLogger("test"), 4096))
        with patch.object(self.r, "retain_schedule_cleanup", side_effect=sqlite3.OperationalError("locked")), \
                self.assertRaises(schedule_plan.PublishedNotSaved):
            publish(self.r)
        self.assertEqual(self.r.list_schedule_cleanup("sound"), [])
        reopened = ServiceRegistry(self.r.path)
        with self.assertRaises(schedule_plan.PublishedNotSaved):
            publish(reopened)
        bot.send_message.assert_awaited_once()
        self.assertEqual([row["message_id"] for row in reopened.list_schedule_cleanup("sound")], [55])
        bot.delete_message.side_effect = None
        bot.send_message.return_value = SimpleNamespace(message_id=77)
        self.assertEqual(publish(reopened)["message_ids"], [77])
        self.assertEqual([call.args for call in bot.delete_message.await_args_list], [(-100555, 55)] * 3)
        self.assertEqual(reopened.list_schedule_cleanup("sound"), [])

    def test_successful_fallback_delete_does_not_requeue_after_ack_error(self):
        import sqlite3
        from aiogram.methods import DeleteMessage
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        for missing in (False, True):
            with self.subTest(missing=missing):
                bot = fake_bot()
                if missing:
                    bot.delete_message.side_effect = TelegramBadRequest(
                        method=DeleteMessage(chat_id=-100555, message_id=11),
                        message="Bad Request: message to delete not found")
                with patch.object(self.r, "retain_schedule_cleanup", side_effect=sqlite3.OperationalError("locked")), \
                        patch.object(self.r, "complete_schedule_cleanup", side_effect=sqlite3.OperationalError("locked")), \
                        self.assertRaises(schedule_plan.PublishedNotSaved):
                    asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                                       logging.getLogger("test"), 4096))
                asyncio.run(schedule_plan._remove_pending_publications(
                    bot, self.r, "sound", "2027-01", logging.getLogger("test")))
                bot.delete_message.assert_awaited_once_with(-100555, 11)

    def test_retention_failure_still_deletes_known_messages(self):
        import sqlite3
        for rejected in (False, True):
            with self.subTest(rejected=rejected):
                plan = self.save("sound", "2027-01-03")
                self.save("kitchen", "2027-01-03", approved=True)
                check = together_approval.check_plan(self.r, plan)
                self.r.set_group_chat(1001, "sound", -100555, enabled=True)
                bot = fake_bot()
                async def sent(*args, **kwargs):
                    if rejected:
                        self.save("kitchen", "2027-01-10", approved=True)
                    return SimpleNamespace(message_id=55)
                bot.send_message.side_effect = sent
                retain, calls = self.r.retain_schedule_cleanup, []
                def failing(*args, **kwargs):
                    calls.append(True)
                    if rejected and len(calls) == 1:
                        return retain(*args, **kwargs)
                    raise sqlite3.OperationalError("cannot retain")
                with patch.object(self.r, "retain_schedule_cleanup", side_effect=failing), \
                        self.assertRaises(StaleTogetherConfirmation if rejected else sqlite3.OperationalError):
                    asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                                       logging.getLogger("test"), 4096, expected_together=check.revisions))
                bot.delete_message.assert_awaited_once_with(-100555, 55)
                self.assertEqual(self.r.list_schedule_cleanup("sound"), [])

    def test_concurrent_publication_does_not_clean_an_active_attempt(self):
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        async def run():
            first, second = fake_bot(), fake_bot()
            entered, release, calls = asyncio.Event(), asyncio.Event(), []
            async def sent(*args, **kwargs):
                calls.append(True)
                if len(calls) > 1:
                    entered.set()
                    await release.wait()
                    raise RuntimeError("partial send")
                return SimpleNamespace(message_id=55)
            first.send_message.side_effect = sent
            second.send_message.return_value = SimpleNamespace(message_id=99)
            task = asyncio.create_task(schedule_plan.publish(first, self.r, self.r.get_service("sound"), plan,
                                       1001, logging.getLogger("test"), 60, expected_together=check.revisions))
            await asyncio.wait_for(entered.wait(), 2)
            reopened = ServiceRegistry(self.r.path)
            other = asyncio.create_task(schedule_plan.publish(second, reopened, reopened.get_service("sound"), plan,
                                        1001, logging.getLogger("test"), 4096, expected_together=check.revisions))
            await asyncio.sleep(0.01)
            second.delete_message.assert_not_awaited()
            second.send_message.assert_not_awaited()
            release.set()
            results = await asyncio.gather(task, other, return_exceptions=True)
            self.assertIsInstance(results[0], RuntimeError)
            self.assertIsInstance(results[1], dict)
            self.assertEqual(self.r.list_schedule_cleanup("sound"), [])
        asyncio.run(run())

    def test_partial_send_failed_cleanup_is_durable_and_retried_before_new_send(self):
        from itertools import count
        plan = self.save("sound", "2027-01-03")
        check = together_approval.check_plan(self.r, plan)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        calls, journal_at_second_send = [], []
        async def partial(*args, **kwargs):
            calls.append(True)
            if len(calls) > 1:
                journal_at_second_send.extend(self.r.list_schedule_cleanup("sound"))
                raise RuntimeError("second part failed")
            return SimpleNamespace(message_id=55)
        bot.send_message.side_effect = partial
        bot.delete_message.side_effect = RuntimeError("delete failed")
        with self.assertRaises(schedule_plan.PublishedNotSaved) as caught:
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                               logging.getLogger("test"), 60, expected_together=check.revisions))
        self.assertTrue(caught.exception.cleanup_pending)
        self.assertEqual(journal_at_second_send, [
            {"month": "2027-01", "chat_id": -100555, "message_id": 55}])
        reopened = ServiceRegistry(self.r.path)
        self.assertEqual(reopened.list_schedule_cleanup("sound"), [
            {"month": "2027-01", "chat_id": -100555, "message_id": 55}])
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])
        events, ids = [], count(77)
        async def deleted(chat, message_id):
            events.append(("delete", message_id))
        async def sent(*args, **kwargs):
            message_id = next(ids)
            events.append(("send", message_id))
            return SimpleNamespace(message_id=message_id)
        bot.delete_message.side_effect = deleted
        bot.send_message.side_effect = sent
        asyncio.run(schedule_plan.publish(bot, reopened, reopened.get_service("sound"), plan, 1001,
                                           logging.getLogger("test"), 60, expected_together=check.revisions))
        self.assertEqual(events[0], ("delete", 55))
        self.assertTrue(any(kind == "send" for kind, _ in events))
        self.assertEqual(reopened.list_schedule_cleanup("sound"), [])

    def test_pending_cleanup_of_other_month_does_not_block_current_graph(self):
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.retain_schedule_cleanup("sound", "2026-12", -100555, [55])
        bot = fake_bot()
        asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                           logging.getLogger("test"), 4096))
        bot.delete_message.assert_not_awaited()
        bot.send_message.assert_awaited()
        self.assertEqual(self.r.list_schedule_cleanup("sound")[0]["message_id"], 55)

    def test_pending_cleanup_failure_blocks_new_publication(self):
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.retain_schedule_cleanup("sound", "2027-01", -100555, [55])
        bot = fake_bot()
        bot.delete_message.side_effect = RuntimeError("still cannot delete")
        with self.assertRaises(schedule_plan.PublishedNotSaved):
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                               logging.getLogger("test"), 4096))
        bot.send_message.assert_not_awaited()
        self.assertEqual(self.r.list_schedule_cleanup("sound")[0]["message_id"], 55)

    def test_cancelled_partial_cleanup_keeps_known_message_for_recovery(self):
        plan = self.save("sound", "2027-01-03")
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        bot = fake_bot()
        calls = []
        async def partial(*args, **kwargs):
            calls.append(True)
            if len(calls) > 1:
                raise asyncio.CancelledError()
            return SimpleNamespace(message_id=55)
        bot.send_message.side_effect = partial
        bot.delete_message.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(schedule_plan.publish(bot, self.r, self.r.get_service("sound"), plan, 1001,
                                               logging.getLogger("test"), 60))
        self.assertEqual(self.r.list_schedule_cleanup("sound")[0]["message_id"], 55)
        self.assertIsNone(self.r.get_schedule_plan("sound", "2027-01")["approved"])

    def test_stale_poll_request_is_retired_and_stopped_after_reapproval(self):
        from bot.replacement import finish_replacement
        from zoneinfo import ZoneInfo
        self.save("sound", "2027-01-03", approved=True)
        self.save("kitchen", "2027-01-03", approved=True)
        self.r.create_replacement_poll("stale", "sound", "2027-01-03", self.tasks["sound"],
                                       "Ivan", 111, -10001, 201, 1001, "2027-01-02T00:00:00+00:00")
        poll = self.r.get_replacement_poll("stale")
        self.save("sound", "2027-01-03", approved=True)
        check = together_approval.check_replacement(self.r, "sound", date(2027, 1, 3),
                                                   self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333})
        bot = fake_bot()
        self.assertFalse(asyncio.run(finish_replacement(
            bot, self.r, poll, {"name": "Other", "telegram_id": 333}, source="admin", actor_id=1001,
            admin_actor_id=1001, tz=ZoneInfo("UTC"), logger=logging.getLogger("test"),
            report_limit=4096, expected_together=check.revisions)))
        bot.stop_poll.assert_awaited_once_with(-10001, 201)
        self.assertTrue(self.r.get_replacement_poll("stale")["filled"])
        self.assertEqual(self.r.get_replacement_poll("stale")["status"], "closed")
        self.assertEqual(self.r.list_replacements("sound", "2027-01-03"), [])

    def test_guarded_preview_describes_separate_post_and_unguarded_edit_does_not(self):
        plan = self.save("sound", "2027-01-03", approved=True)
        self.r.set_group_chat(1001, "sound", -100555, enabled=True)
        self.r.approve_schedule_plan(1001, "sound", "2027-01", plan["slots"],
                                     chat_id=-100555, message_id=41)
        plan = self.r.get_schedule_plan("sound", "2027-01")
        service = self.r.get_service("sound")
        self.assertEqual(schedule_plan.publication_preview_action(service, plan, ("text",)),
                         "Обновится сообщение в чате.")
        self.assertIn("отдельным сообщением", schedule_plan.publication_preview_action(
            service, plan, ("text",), guarded=True))
        self.assertIn("заново", schedule_plan.publication_preview_action(
            service, plan, ("text", "png"), guarded=True))

    def test_guarded_poll_commits_claim_before_stopping_telegram_poll(self):
        from bot.replacement import finish_replacement
        from zoneinfo import ZoneInfo
        self.save("sound", "2027-01-03", approved=True)
        self.save("kitchen", "2027-01-03", approved=True)
        check = together_approval.check_replacement(self.r, "sound", date(2027, 1, 3),
                                                   self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333})
        self.r.create_replacement_poll("committed", "sound", "2027-01-03", self.tasks["sound"],
                                       "Ivan", 111, -10001, 201, 1001, "2027-01-02T00:00:00+00:00")
        poll = self.r.get_replacement_poll("committed")
        bot = fake_bot()
        observed = []
        async def stopped(*args):
            observed.append((self.r.get_replacement_poll("committed")["filled"],
                             self.r.list_replacements("sound", "2027-01-03")))
        bot.stop_poll.side_effect = stopped
        self.assertTrue(asyncio.run(finish_replacement(
            bot, self.r, poll, {"name": "Other", "telegram_id": 333}, source="admin", actor_id=1001,
            admin_actor_id=1001, tz=ZoneInfo("UTC"), logger=logging.getLogger("test"),
            report_limit=4096, expected_together=check.revisions)))
        bot.stop_poll.assert_awaited_once()
        self.assertEqual(len(observed), 1)
        self.assertTrue(observed[0][0])
        self.assertEqual(observed[0][1][0]["new_name"], "Other")

    def test_stale_request_confirmation_leaves_poll_open_and_unclaimed(self):
        from bot.replacement import finish_replacement
        from zoneinfo import ZoneInfo
        self.save("kitchen", "2027-01-03", approved=True)
        self.save("sound", "2027-01-03", approved=True)
        check = together_approval.check_replacement(
            self.r, "sound", date(2027, 1, 3), self.tasks["sound"], "Ivan", {"name": "Other", "telegram_id": 333},
        )
        self.r.create_replacement_poll("guard", "sound", "2027-01-03", self.tasks["sound"],
                                       "Ivan", 111, -10001, 201, 1001, "2027-01-02T00:00:00+00:00")
        poll = self.r.get_replacement_poll("guard")
        bot = fake_bot()

        original = self.r.set_replacement
        def change_peer(*args, **kwargs):
            self.save("kitchen", "2027-01-10", approved=True)
            return original(*args, **kwargs)

        with patch.object(self.r, "set_replacement", side_effect=change_peer), \
                patch.object(self.r, "release_replacement_request", side_effect=RuntimeError("release must not run")), \
                self.assertRaises(StaleTogetherConfirmation):
            asyncio.run(finish_replacement(
                bot, self.r, poll, {"name": "Other", "telegram_id": 333},
                source="admin", actor_id=1001, admin_actor_id=1001,
                tz=ZoneInfo("UTC"), logger=logging.getLogger("test-together-approval"),
                report_limit=4096, expected_together=check.revisions,
            ))
        self.assertFalse(self.r.get_replacement_poll("guard")["filled"])
        self.assertEqual(self.r.get_replacement_poll("guard")["status"], "open")
        bot.stop_poll.assert_not_awaited()
        self.assertEqual(self.r.list_replacements("sound", "2027-01-03"), [])
        bot.send_message.assert_not_awaited()


class TogetherApprovalHandlerTest(unittest.TestCase):
    def setUp(self):
        from tests.test_handlers import ServiceManagementHandlerTest
        from bot.readiness import month_sundays
        self.h = ServiceManagementHandlerTest()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        self.r = self.h.registry
        today = datetime.now(self.h.context.timezone).date()
        year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        self.days = [day.isoformat() for day in month_sundays(year, month)]
        self.month = f"{year:04d}-{month:02d}"
        self.tasks = {}
        for service, name, user in (("sound", "Ivan", 111), ("kitchen", "Luda", 222)):
            self.r.set_service_enabled(67890, service, True)
            task = self.r.list_service_tasks(service)[0]["name"]
            self.tasks[service] = task
            self.r.set_service_task_day(67890, service, task, 0)
            self.r.bind_service_member(67890, service, name, user, tasks=[task])
        self.r.bind_service_member(67890, "sound", "Other", 333, username="other", tasks=[self.tasks["sound"]])
        self.r.set_member_together(67890, "sound", "Ivan", "kitchen", "Luda")
        self.r.set_group_chat(67890, "sound", -100555, enabled=True)
        self.h.context.bot.send_message.return_value = SimpleNamespace(message_id=99)

    def save(self, service, day, approved=False):
        people = self.r.readiness_people(service)
        name = {"sound": "Ivan", "kitchen": "Luda"}[service]
        key = next(p["key"] for p in people if p["name"] == name)
        slots = {day: {self.tasks[service]: [key]}}
        self.r.save_schedule_draft(service, self.month, run_id=None, dates=[day],
                                   tasks=[{"name": self.tasks[service], "needed": 1, "max": 1, "day": 0}],
                                   slots=slots, last_served={})
        if approved:
            self.r.approve_schedule_plan(67890, service, self.month, slots, chat_id=None, message_id=None)
        return self.r.get_schedule_plan(service, self.month)

    async def press(self, data, handler="on_readiness", *, actor_id=67890):
        cb = SimpleNamespace(data=data, from_user=SimpleNamespace(id=actor_id),
                             message=self.h.message(actor_id, ""), answer=AsyncMock())
        await self.h.callback_handler(handler)(cb)
        return cb

    def button(self, cb, prefix):
        return next(data for data in self.h.callback_data_list(cb.message) if data.startswith(prefix))

    def _check_former_chat_cleanup_after_publication(self, *, approved_only):
        from bot import readiness
        from tests.test_max_api import mock_max
        self.save("kitchen", self.days[0], True)
        plan = self.save("sound", self.days[0])
        if approved_only:
            self.r.approve_schedule_plan(67890, "sound", self.month, plan["slots"],
                                         chat_id=-100777, message_id=41)
        self.r.retain_schedule_cleanup("sound", self.month, -100777, [66])
        client, session, _ = mock_max()
        self.r.max_client = client
        code = self.r.issue_max_link_code(67890, "sound")
        self.r.redeem_max_link_code(code, -9001, "Команда")
        bot = self.h.context.bot
        bot.pin_chat_message = AsyncMock()
        month = self.month.replace("-", "")

        async def run():
            await client.deliver(self.r, Mock())
            session.request.reset_mock()
            started, release = asyncio.Event(), asyncio.Event()
            async def delete(chat_id, message_id):
                if chat_id == -100777:
                    started.set()
                    await release.wait()
                    raise RuntimeError("no former-chat access")
            bot.delete_message.side_effect = delete
            if approved_only:
                preview = await self.press(f"spub:open:sound:{month}", "on_schedule_publication")
                send = self.press(self.button(preview, "spub:send:"), "on_schedule_publication")
            else:
                opened = await self.press(f"rdy:plan:sound:{month}")
                ask = await self.press(self.button(opened, "rdy:pok:"))
                approved = await self.press(self.button(ask, "rdy:pokok:"))
                self.assertIn("Отправить в чат служения?", approved.message.answer.await_args.args[0])
                self.assertFalse(started.is_set())
                session.request.assert_not_called()
                composer = await self.press(self.button(approved, "spub:review:"), "on_schedule_publication")
                preview = await self.press(self.button(composer, "spub:open:"), "on_schedule_publication")
                send = self.press(self.button(preview, "spub:send:"), "on_schedule_publication")
            publishing = asyncio.create_task(send)
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertFalse(readiness.service_lock("sound").locked())
                self.assertEqual(self.r.get_schedule_plan("sound", self.month)["message_ids"], [99])
                self.assertIn("Ivan", session.request.call_args.kwargs["json"]["text"])
                if not approved_only:
                    async with readiness.service_lock("sound"):
                        current = self.r.set_schedule_slots(67890, "sound", self.month, {
                            self.days[0]: {self.tasks["sound"]: ["Other"]},
                        })
            finally:
                release.set()
                sent = await publishing
            text = "\n".join(call.args[0] for call in sent.message.answer.await_args_list)
            self.assertIn("Не удалось убрать части неутверждённого графика", text)
            self.assertNotIn("удалить прежний график", text)
            if not approved_only:
                self.assertIn("График отправлен в чат служения", text)
                self.assertEqual(self.r.get_schedule_plan("sound", self.month)["slots"], current["slots"])
            self.assertEqual([call.args for call in bot.delete_message.await_args_list
                              if call.args and call.args[0] == -100777], [(-100777, 66)])
            self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [66])
        asyncio.run(run())

    def test_explicit_send_after_approval_cleans_former_fragments_outside_lock(self):
        self._check_former_chat_cleanup_after_publication(approved_only=False)

    def test_repost_cleans_former_fragments_after_commit_and_max_outside_lock(self):
        self._check_former_chat_cleanup_after_publication(approved_only=True)

    def _check_guarded_text_update(self, *, removed):
        self.r.set_member_together(67890, "sound", "Ivan")
        self.save("sound", self.days[0])
        task = self.tasks["sound"]
        before = {self.days[0]: {task: ["Ivan"] if removed else []}}
        self.r.set_schedule_slots(67890, "sound", self.month, before)
        self.r.approve_schedule_plan(67890, "sound", self.month, before, chat_id=-100555, message_id=41)
        self.r.set_schedule_slots(67890, "sound", self.month, {self.days[0]: {task: ["Other"]}})
        bot = self.h.context.bot
        bot.pin_chat_message = AsyncMock()

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}")
            ask = await self.press(self.button(opened, "rdy:pok:"))
            approved = await self.press(self.button(ask, "rdy:pokok:"))
            self.assertFalse(any(c.args[0] == -100555 for c in bot.send_message.await_args_list))
            bot.edit_message_text = AsyncMock()
            composer = await self.press(self.button(approved, "spub:review:"), "on_schedule_publication")
            preview = await self.press(self.button(composer, "spub:open:"), "on_schedule_publication")
            self.assertIn("Текстовое уведомление об изменениях", preview.message.answer.await_args.args[0])
            await self.press(self.button(preview, "spub:send:"), "on_schedule_publication")
            posts = [call for call in bot.send_message.await_args_list if call.args[0] == -100555]
            self.assertEqual(len(posts), 1)
            self.assertIn('href="tg://user?id=333"', posts[0].args[1])
            if removed:
                self.assertIn('href="tg://user?id=111"', posts[0].args[1])
            self.assertEqual(posts[0].kwargs["reply_parameters"].message_id, 41)

        asyncio.run(run())

    def test_explicit_text_update_mentions_added_member(self):
        self._check_guarded_text_update(removed=False)

    def test_explicit_text_update_mentions_removed_member(self):
        self._check_guarded_text_update(removed=True)

    def _check_edit_during_approval_summary(self, *, repeated):
        from bot import readiness

        self.r.set_member_together(67890, "sound", "Ivan")
        self.save("sound", self.days[0])
        self.h.context.bot.pin_chat_message = AsyncMock()
        summarize = schedule_plan.plan_summary
        drafts = []

        def edit(*args, **kwargs):
            self.assertFalse(readiness.service_lock("sound").locked())
            drafts.append(kwargs["draft"])
            if repeated:
                self.r.set_schedule_slots(67890, "sound", self.month, {
                    self.days[0]: {self.tasks["sound"]: ["Ivan" if len(drafts) == 1 else "Other"]},
                })
            return summarize(*args, **kwargs)

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}")
            preview = await self.press(self.button(opened, "rdy:pok:"))
            async def concurrent_edit(*args, **kwargs):
                self.r.set_schedule_slots(67890, "sound", self.month, {
                    self.days[0]: {self.tasks["sound"]: ["Other"]},
                })
                return SimpleNamespace(message_id=98)

            with (patch.object(schedule_plan, "plan_summary", side_effect=edit),
                  patch.object(self.h.context.bot, "send_message", side_effect=concurrent_edit)):
                result = await self.press(self.button(preview, "rdy:pokok:"))
            self.assertEqual(drafts, [True, False] if repeated else [True])
            text = "\n".join(call.args[0] for call in result.message.answer.await_args_list)
            self.assertIn("График утверждён.", text)
            if repeated:
                self.assertEqual(self.h.callback_data_list(result.message), [])
                self.assertNotIn("• Other", text)
            else:
                self.assertIn("• Other", text)
                current = self.r.get_schedule_plan("sound", self.month)
                self.assertTrue(self.button(result, "rdy:pok:").endswith("." + schedule_plan.revision(current)))

        asyncio.run(run())

    def test_approval_refreshes_summary_after_concurrent_edit(self):
        self._check_edit_during_approval_summary(repeated=False)

    def test_approval_sends_only_result_after_two_concurrent_edits(self):
        self._check_edit_during_approval_summary(repeated=True)

    def _check_result_guard(self, stage):
        import inspect
        import sqlite3
        from bot.navigation import NAV_HINT

        self.r.set_member_together(67890, "sound", "Ivan")
        self.save("sound", self.days[0])
        self.h.context.bot.pin_chat_message = AsyncMock()
        approve = self.r.approve_schedule_without_publication
        load = self.r.get_schedule_plan
        shown = []

        def attempt(*args, **kwargs):
            if stage in {"restore", "current_month"}:
                with self.r._connection() as db:
                    db.execute("DELETE FROM schedule_plans WHERE service_id = 'sound'")
                raise StaleTogetherConfirmation()
            return approve(*args, **kwargs)

        def read(*args, **kwargs):
            if stage == "read_error" and NAV_HINT in shown:
                raise sqlite3.OperationalError("read failed after navigation")
            return load(*args, **kwargs)

        async def answer(text, **kwargs):
            shown.append(text)
            if text == NAV_HINT and stage == "restore":
                self.save("sound", self.days[0])
            elif text == NAV_HINT and stage == "current_month":
                month = datetime.now(self.h.context.timezone).strftime("%Y-%m")
                self.r.create_readiness_run("sound", month, status="skipped")
            elif (text == NAV_HINT and stage == "navigation") or (
                text == "часть 1" and stage in {"chunks", "cleanup_error"}
            ):
                self.r.set_schedule_slots(67890, "sound", self.month, {
                    self.days[0]: {self.tasks["sound"]: ["Other"]},
                })
            return SimpleNamespace(message_id=300 + len(shown))

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}")
            preview = await self.press(self.button(opened, "rdy:pok:"))
            handler = self.h.callback_handler("on_readiness")
            state = inspect.getclosurevars(handler).nonlocals
            state["nav_state"][67890]["hint_stale"] = True
            message = self.h.message(67890, "")
            message.answer.side_effect = answer
            cb = SimpleNamespace(data=self.button(preview, "rdy:pokok:"), from_user=message.from_user,
                                 message=message, answer=AsyncMock())
            with (
                patch.object(self.r, "approve_schedule_without_publication", side_effect=attempt),
                patch.object(self.r, "get_schedule_plan", side_effect=read),
                patch("bot.handlers.render_screen_chunks", return_value=["часть 1", "часть 2"]),
                patch("bot.handlers.clean_previous_message_by_id", new_callable=AsyncMock) as clean,
            ):
                if stage == "cleanup_error":
                    clean.side_effect = RuntimeError("failed after fallback")
                await handler(cb)
            if stage in {"chunks", "cleanup_error"}:
                self.assertEqual(shown[:-1], [NAV_HINT, "часть 1"])
                self.assertIn((self.h.context.bot, 67890, 302), [call.args[:3] for call in clean.await_args_list])
            else:
                self.assertEqual(shown[:-1], [NAV_HINT])
            if stage in {"restore", "current_month"}:
                self.assertIn("связанные даты изменились", shown[-1])
            else:
                self.assertIn("График утверждён.", shown[-1])
            self.assertEqual(self.h.callback_data_list(message), [])

        asyncio.run(run())

    def test_result_guard_rechecks_plan_after_navigation(self):
        self._check_result_guard("navigation")

    def test_result_guard_removes_partial_screen_on_edit_between_chunks(self):
        self._check_result_guard("chunks")

    def test_result_guard_rechecks_missing_plan_before_readiness(self):
        self._check_result_guard("restore")

    def test_result_guard_rechecks_other_visible_readiness_month(self):
        self._check_result_guard("current_month")

    def test_result_guard_preserves_notice_on_failed_read(self):
        self._check_result_guard("read_error")

    def test_result_cleanup_error_does_not_repeat_fallback(self):
        self._check_result_guard("cleanup_error")

    async def _prepare_result_callback(self, actor_id=67890):
        self.r.set_member_together(67890, "sound", "Ivan")
        self.save("sound", self.days[0])
        self.h.context.bot.pin_chat_message = AsyncMock()
        opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}", actor_id=actor_id)
        preview = await self.press(self.button(opened, "rdy:pok:"), actor_id=actor_id)
        message = self.h.message(actor_id, "")
        return SimpleNamespace(data=self.button(preview, "rdy:pokok:"), from_user=message.from_user,
                               message=message, answer=AsyncMock())

    def test_result_telegram_error_sends_only_saved_outcome(self):
        async def run():
            cb = await self._prepare_result_callback()
            cb.message.answer.side_effect = [
                TelegramBadRequest(method=None, message="screen failed"), SimpleNamespace(message_id=500),
            ]
            await self.h.callback_handler("on_readiness")(cb)
            screen, fallback = cb.message.answer.await_args_list
            self.assertIsNotNone(screen.kwargs.get("reply_markup"))
            self.assertIn("График утверждён.", fallback.args[0])
            self.assertNotIn("Ivan", fallback.args[0])
            self.assertIsNone(fallback.kwargs.get("reply_markup"))
            self.assertIsNotNone(self.r.get_schedule_plan("sound", self.month)["approved"])
        asyncio.run(run())

    def _check_long_result_fallback(self, *, revoke):
        from bot.ui import visible_units

        self.r.add_service_admin(67890, "sound", 777)
        changes = "\n".join(f"Строка {i:04d} · Ivan → Other" for i in range(400))

        async def run():
            cb = await self._prepare_result_callback(777)
            plan = self.r.get_schedule_plan("sound", self.month)
            sent = []

            async def answer(text, **kwargs):
                sent.append(text)
                if revoke and len(sent) == 1:
                    self.r.remove_service_admin(67890, "sound", 777)
                return SimpleNamespace(message_id=len(sent))

            cb.message.answer.side_effect = answer
            with (
                patch.object(self.r, "approve_schedule_without_publication", side_effect=ValueError(changes)),
                patch.object(schedule_plan, "plan_summary", side_effect=RuntimeError("screen failed")),
                patch("bot.handlers._notify_admin", new_callable=AsyncMock) as notify,
            ):
                await self.h.callback_handler("on_readiness")(cb)
            self.assertIn("Строка 0000", sent[0])
            self.assertTrue(all(visible_units(part.replace("<b>", "").replace("</b>", "")) <= 4096 for part in sent))
            if revoke:
                self.assertEqual(sent[1:], ["❌ Недостаточно прав."])
                self.assertNotIn("Строка 0399", sent[0])
                notify.assert_awaited_once()
                self.assertEqual(notify.await_args.args[1], self.h.context.admin_id)
                self.assertIn(changes, notify.await_args.args[2])
            else:
                self.assertGreater(len(sent), 1)
                text = "\n".join(sent).replace("<b>", "").replace("</b>", "")
                self.assertIn(changes, text)
                self.assertEqual(text.count("Ivan → Other"), 400)
                notify.assert_not_awaited()

        asyncio.run(run())

    def test_long_result_fallback_delivers_all_changes_in_telegram_parts(self):
        self._check_long_result_fallback(revoke=False)

    def test_long_result_fallback_rechecks_access_between_parts(self):
        self._check_long_result_fallback(revoke=True)

    def test_result_failed_fallback_is_logged_once_without_generic_screen(self):
        async def run():
            cb = await self._prepare_result_callback()
            cb.message.answer.side_effect = OSError("chat unavailable")
            with patch.object(schedule_editor, "publication_status", side_effect=RuntimeError("screen failed")):
                await self.h.callback_handler("on_readiness")(cb)
            cb.message.answer.assert_awaited_once()
            self.assertIn("График утверждён.", cb.message.answer.await_args.args[0])
            self.h.context.debug_logger.exception.assert_any_call("Не удалось отправить итог утверждения без экрана")
        asyncio.run(run())

    def test_result_error_after_revocation_does_not_disclose_schedule(self):
        async def run():
            self.r.add_service_admin(67890, "sound", 777)
            cb = await self._prepare_result_callback(777)

            def revoke(*args, **kwargs):
                self.r.remove_service_admin(67890, "sound", 777)
                raise OSError("render failed")

            with patch.object(schedule_editor, "publication_status", side_effect=revoke), \
                    patch("bot.handlers._notify_admin", new_callable=AsyncMock) as notify:
                await self.h.callback_handler("on_readiness")(cb)
            notify.assert_awaited_once()
            self.assertEqual(notify.await_args.args[1], self.h.context.admin_id)
            self.assertIn("График утверждён.", notify.await_args.args[2])
            cb.message.answer.assert_awaited_once_with("❌ Недостаточно прав.", parse_mode=None)
        asyncio.run(run())

    def test_approval_does_not_clean_old_fragments(self):
        async def run():
            cb = await self._prepare_result_callback()
            self.r.retain_schedule_cleanup("sound", self.month, -100777, [66])
            with patch.object(schedule_plan, "cleanup_former_fragments", new=AsyncMock()) as cleanup:
                await self.h.callback_handler("on_readiness")(cb)
                cleanup.assert_not_awaited()
            text = cb.message.answer.await_args.args[0]
            self.assertIn("График утверждён.", text)
            self.assertIn("Отправить в чат служения?", text)
            self.assertEqual([row["message_id"] for row in self.r.list_schedule_cleanup("sound")], [66])
        asyncio.run(run())

    def test_result_render_cancellation_does_not_trigger_fallback(self):
        async def run():
            cb = await self._prepare_result_callback()
            with patch.object(schedule_editor, "publication_status", side_effect=asyncio.CancelledError()), \
                    self.assertRaises(asyncio.CancelledError):
                await self.h.callback_handler("on_readiness")(cb)
            cb.message.answer.assert_not_awaited()
        asyncio.run(run())

    def test_stale_after_approval_rejects_review_and_keeps_old_publication(self):
        self.r.set_member_together(67890, "sound", "Ivan")
        plan = self.save("sound", self.days[0])
        self.r.approve_schedule_plan(67890, "sound", self.month, plan["slots"],
                                     chat_id=-100555, message_id=41)
        self.r.set_schedule_slots(67890, "sound", self.month, {
            self.days[0]: {self.tasks["sound"]: ["Other"]},
        })

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}")
            ask = await self.press(self.button(opened, "rdy:pok:"))
            done = await self.press(self.button(ask, "rdy:pokok:"))
            self.r.set_service_task_day(67890, "sound", self.tasks["sound"], 1)
            result = await self.press(self.button(done, "spub:review:"), "on_schedule_publication")
            self.assertIn("График изменился", result.answer.await_args.args[0])
            result.message.answer.assert_not_awaited()
            current = self.r.get_schedule_plan("sound", self.month)
            self.assertEqual(current["message_ids"], [41])
            self.assertEqual(current["approved"][self.days[0]][self.tasks["sound"]], ["Other"])
            self.assertFalse(any(call.args[0] == -100555 for call in self.h.context.bot.send_message.await_args_list))

        asyncio.run(run())

    def _reject_together_approval(self, change, *, actor_id=67890):
        self.save("kitchen", self.days[0], True)
        self.save("sound", self.days[0])

        def reject(*args, **kwargs):
            change()
            raise StaleTogetherConfirmation()

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}", actor_id=actor_id)
            preview = await self.press(self.button(opened, "rdy:pok:"), actor_id=actor_id)
            with patch.object(self.r, "approve_schedule_without_publication", side_effect=reject) as approve:
                result = await self.press(self.button(preview, "rdy:pokok:"), actor_id=actor_id)
                approve.assert_called_once()
            return ("\n".join(call.args[0] for call in result.message.answer.await_args_list),
                    self.h.callback_data_list(result.message))

        return asyncio.run(run())

    def test_rejected_together_approval_shows_current_assignments(self):
        text, buttons = self._reject_together_approval(lambda: self.r.set_schedule_slots(
            67890, "sound", self.month, {self.days[0]: {self.tasks["sound"]: ["Other"]}},
        ))
        self.assertIn("связанные даты изменились", text)
        self.assertIn("• Other", text)
        self.assertNotIn("• Ivan", text)
        self.assertTrue(any(data.startswith("rdy:pok:") for data in buttons))

    def test_rejected_approval_returns_to_readiness_if_draft_disappeared(self):
        def remove():
            with self.r._connection() as connection:
                connection.execute("DELETE FROM schedule_plans WHERE service_id = 'sound'")

        text, buttons = self._reject_together_approval(remove)
        self.assertIn("связанные даты изменились", text)
        self.assertNotIn("Ivan", text)
        self.assertFalse(any(data.startswith("rdy:pok:") for data in buttons))
        self.assertIsNone(self.r.get_schedule_plan("sound", self.month))

    def test_rejected_approval_returns_to_new_poll(self):
        text, buttons = self._reject_together_approval(lambda: self.r.create_readiness_run(
            "sound", self.month, status="open", dates=self.days, deadline=f"{self.month}-01T00:00:00+00:00",
        ))
        self.assertIn("🟢 идёт до", text)
        self.assertNotIn("Ivan", text)
        self.assertFalse(any(data.startswith("rdy:pok:") for data in buttons))

    def test_rejected_approval_does_not_show_plan_after_admin_revocation(self):
        self.r.add_service_admin(67890, "sound", 777)
        text, buttons = self._reject_together_approval(
            lambda: self.r.remove_service_admin(67890, "sound", 777), actor_id=777,
        )
        self.assertIn("Недостаточно прав", text)
        self.assertNotIn("Ivan", text)
        self.assertEqual(buttons, [])

    def _check_revoked_approval(self, stage):
        self.r.add_service_admin(67890, "sound", 777)
        self.save("kitchen", self.days[0], True)
        plan = self.save("sound", self.days[0])
        bot = self.h.context.bot
        publication_status = schedule_editor.publication_status
        check = together_approval.check_plan

        def revoke(when):
            if stage == when:
                self.r.remove_service_admin(67890, "sound", 777)

        def check_plan(*args, **kwargs):
            revoke("before")
            return check(*args, **kwargs)

        approve_plan = self.r.approve_schedule_without_publication

        def approve(*args, **kwargs):
            if stage == "failure":
                revoke("failure")
                raise ValueError("Устаревший график")
            result = approve_plan(*args, **kwargs)
            revoke("approve")
            return result

        async def send(chat_id, text, **kwargs):
            if chat_id == 777:
                revoke("chunk")
            return SimpleNamespace(message_id=98)

        def excel_file(*args):
            revoke("file")
            return b"xlsx"

        def status(*args, **kwargs):
            revoke("summary")
            return publication_status(*args, **kwargs)

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}", actor_id=777)
            preview = await self.press(self.button(opened, "rdy:pok:"), actor_id=777)
            bot.send_message.reset_mock()
            bot.send_message.side_effect = send
            with (
                patch.object(together_approval, "check_plan", side_effect=check_plan),
                patch.object(self.r, "approve_schedule_without_publication", side_effect=approve) as attempt,
                patch.object(schedule_plan, "excel_text", return_value="Ivan\n" * 1000),
                patch.object(schedule_plan, "has_sheet_columns", return_value=True),
                patch.object(schedule_plan, "has_unresolved_range", return_value=False),
                patch.object(schedule_plan, "excel_file", side_effect=excel_file),
                patch.object(schedule_editor, "publication_status", side_effect=status),
            ):
                result = await self.press(self.button(preview, "rdy:pokok:"), actor_id=777)
            self.assertEqual(attempt.call_count, 0 if stage == "before" else 1)
            result.message.answer.assert_awaited_once_with("❌ Недостаточно прав.", parse_mode=None)
            calls = bot.send_message.await_args_list
            sent = [call.args[1] for call in calls if call.args[0] == 777]
            if stage in {"before", "approve", "failure"}:
                self.assertEqual(sent, [])
            elif stage == "chunk":
                self.assertEqual(len(sent), 1)
            if stage != "summary":
                bot.send_document.assert_not_awaited()
            notices = [call.args[1] for call in calls if call.args[0] == self.h.context.admin_id]
            if stage == "before":
                self.assertEqual(notices, [])
                return
            self.assertEqual(len(notices), 1)
            self.assertIn("ЗВУК", notices[0])
            self.assertIn(self.month, notices[0])
            if stage == "failure":
                self.assertIn("Устаревший график", notices[0])
            else:
                self.assertIn("График утверждён.", notices[0])

        asyncio.run(run())

    def test_revocation_before_approval_does_not_notify_admin(self):
        self._check_revoked_approval("before")

    def test_revocation_forwards_success_without_sending_excel(self):
        self._check_revoked_approval("approve")

    def test_revocation_forwards_approval_error(self):
        self._check_revoked_approval("failure")

    def test_revocation_stops_remaining_excel_chunks(self):
        self._check_revoked_approval("chunk")

    def test_revocation_during_excel_generation_blocks_document(self):
        self._check_revoked_approval("file")

    def test_revocation_during_summary_redirects_dialog_fallback(self):
        self._check_revoked_approval("summary")

    def test_excel_confirmation_refreshes_joint_warning_when_peer_changes(self):
        from bot.excel_parser import ServiceEvent, ServiceAssignment
        self.save("kitchen", self.days[0], True)
        self.h.context.load_upcoming_service_events = AsyncMock(return_value=[
            ServiceEvent("sound", date.fromisoformat(self.days[1]),
                         (ServiceAssignment(self.tasks["sound"], "Ivan"),)),
        ])
        async def run():
            loaded = await self.press(f"xls:load:sound:{self.month.replace('-', '')}", "on_excel_schedule")
            warning = await self.press(self.button(loaded, "xls:ok:"), "on_excel_schedule")
            text = "\n".join(c.args[0] for c in warning.message.answer.await_args_list)
            self.assertIn("Luda", text)
            self.assertIsNone(self.r.get_schedule_plan("sound", self.month))
            self.save("kitchen", self.days[2], True)
            refreshed = await self.press(self.button(warning, "xls:warnok:"), "on_excel_schedule")
            text = "\n".join(c.args[0] for c in refreshed.message.answer.await_args_list)
            self.assertIn(date.fromisoformat(self.days[2]).strftime("%d.%m.%Y"), text)
            self.assertIsNone(self.r.get_schedule_plan("sound", self.month))
            await self.press(self.button(refreshed, "xls:warnok:"), "on_excel_schedule")
            self.assertIsNotNone(self.r.get_schedule_plan("sound", self.month)["approved"])
        asyncio.run(run())

    def test_approval_requires_acknowledgement_again_after_peer_changes(self):
        self.save("kitchen", self.days[0], True)
        plan = self.save("sound", self.days[1])

        async def run():
            opened = await self.press(f"rdy:plan:sound:{self.month.replace('-', '')}")
            preview = await self.press(self.button(opened, "rdy:pok:"))
            with patch.object(self.r, "approve_schedule_without_publication", return_value=plan) as approve:
                warning = await self.press(self.button(preview, "rdy:pokok:"))
                self.assertIn("Luda", "\n".join(c.args[0] for c in warning.message.answer.await_args_list))
                approve.assert_not_called()
                self.save("kitchen", self.days[2], True)
                updated = await self.press(self.button(warning, "rdy:pokok:"))
                text = "\n".join(c.args[0] for c in updated.message.answer.await_args_list)
                self.assertIn(date.fromisoformat(self.days[2]).strftime("%d.%m.%Y"), text)
                approve.assert_not_called()
                await self.press(self.button(updated, "rdy:pokok:"))
                approve.assert_called_once()
                self.assertEqual(approve.call_args.kwargs["expected_together"],
                                 together_approval.check_plan(self.r, plan).revisions)
                self.assertNotIn("Luda", "\n".join(approve.call_args.kwargs["acknowledged_warnings"]))

        asyncio.run(run())

    def test_change_command_cannot_bypass_warning_or_disclose_peer_in_group(self):
        self.save("kitchen", self.days[0], True)
        self.save("sound", self.days[0], True)
        from bot.excel_parser import ServiceEvent, ServiceAssignment
        moment = date.fromisoformat(self.days[0])
        self.h.context.load_upcoming_service_events = AsyncMock(return_value=[
            ServiceEvent("sound", moment, (ServiceAssignment(self.tasks["sound"], "Ivan"),)),
        ])

        async def run():
            handler = self.h.message_handler("on_change_command")
            for kind in ("private", "group"):
                msg = self.h.message(67890, f"/change {self.tasks['sound']} @other {moment:%d.%m.%Y}", kind)
                if kind == "group":
                    msg.chat.id = -100555
                await handler(msg)
                text = "\n".join(c.args[0] for c in msg.answer.await_args_list)
                self.assertIn("Для подтверждения", text)
                self.assertEqual("Luda" in text, kind == "private")
                self.assertEqual(self.r.list_replacements("sound", self.days[0]), [])

        asyncio.run(run())

    def test_replacement_screen_rechecks_dates_then_saves_once(self):
        self.save("kitchen", self.days[0], True)
        self.save("sound", self.days[0], True)
        from bot.excel_parser import ServiceEvent, ServiceAssignment
        moment = date.fromisoformat(self.days[0])
        self.h.context.load_upcoming_service_events = AsyncMock(return_value=[
            ServiceEvent("sound", moment, (ServiceAssignment(self.tasks["sound"], "Ivan"),)),
        ])

        async def run():
            def action(cb, name):
                return next(data for data in self.h.callback_data_list(cb.message)
                            if data.startswith("rpl:") and f":{name}:" in data)

            opened = await self.press("rdy:repl:sound")
            week = await self.press(action(opened, "week"), "on_replace_action")
            choices = await self.press(action(week, "item"), "on_replace_action")
            choice = next(button.callback_data
                          for row in choices.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                          for button in row if "Other" in button.text)
            warning = await self.press(choice, "on_replace_action")
            confirmation_row = next(
                row for row in warning.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
                if any(":confirm:" in (button.callback_data or "") for button in row)
            )
            self.assertEqual(len(confirmation_row), 1)
            self.assertIn("Luda", "\n".join(c.args[0] for c in warning.message.answer.await_args_list))
            self.assertEqual(self.r.list_replacements("sound", self.days[0]), [])
            self.save("kitchen", self.days[1], True)
            updated = await self.press(action(warning, "confirm"), "on_replace_action")
            self.assertEqual(self.r.list_replacements("sound", self.days[0]), [])
            # A second queued tap from the older warning cannot acknowledge the refreshed one.
            await self.press(action(warning, "confirm"), "on_replace_action")
            self.assertEqual(self.r.list_replacements("sound", self.days[0]), [])
            self.assertIn(date.fromisoformat(self.days[1]).strftime("%d.%m.%Y"),
                          "\n".join(c.args[0] for c in updated.message.answer.await_args_list))
            # Test the save path while replacing only network announcements with a mock.
            with patch("bot.replacement._announce_replacement", new=AsyncMock(return_value=[])):
                await self.press(action(updated, "confirm"), "on_replace_action")
                await self.press(action(updated, "confirm"), "on_replace_action")
            replacements = self.r.list_replacements("sound", self.days[0])
            self.assertEqual(len(replacements), 1)
            self.assertEqual(replacements[0]["new_name"], "Other")

        asyncio.run(run())

"""Atomic exchanges of approved assignments and durable delivery."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from bot import readiness, replacement, replacement_options, schedule_plan
from bot.excel_parser import RosterMember, ServiceAssignment, ServiceEvent
from bot.service_registry import ServiceRegistry, StaleTogetherConfirmation
from bot.ui import visible_units

ADMIN = 1001
SERVICE = "kitchen"
CHAT = -10001
MAIN, TEAM, DUTY = "старший", "в смене", "Скатерти"
FIRST, SECOND = date(2026, 11, 1), date(2026, 11, 8)
IDS = {"A": 501, "B": 502, "C": 503, "D": 504}


class BatchReplacementTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.registry.initialize(ADMIN, -10002)
        self.registry.set_group_chat(ADMIN, SERVICE, CHAT, enabled=True)
        self.registry.set_service_task_enabled(ADMIN, SERVICE, "пироги", False)
        self.registry.add_service_task(ADMIN, SERVICE, DUTY)
        for name, roles in (("A", [MAIN, DUTY]), ("B", [MAIN, DUTY]),
                            ("C", [TEAM, MAIN]), ("D", [DUTY])):
            for task in roles:
                self.registry.set_responsible_contact(ADMIN, SERVICE, task, name, IDS[name])
        self.approve("required")
        self.bot = AsyncMock()
        self.cancel = MagicMock()

    def approve(self, mode, month=11):
        self.registry.set_task_dependency(ADMIN, SERVICE, DUTY, [MAIN, TEAM], mode=mode)
        slots = {}
        for index, day in enumerate(readiness.month_sundays(2026, month)):
            person = "B" if index == 1 or month == 12 else "A"
            slots[day.isoformat()] = {MAIN: [person], TEAM: ["C"], DUTY: [person]}
        self.registry.import_excel_plan(
            ADMIN, SERVICE, f"2026-{month}", dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.registry, SERVICE), slots=slots, days={},
        )

    def change(self, day, task, old, new):
        return {
            "event_date": day, "task": task, "old_name": old, "old_key": old,
            "old_telegram_id": IDS[old],
            "substitute": {"name": new, "telegram_id": IDS[new], "username": ""},
            "expected_assignments": self.registry.effective_assignments(SERVICE, day.isoformat(), keyed=True),
            "expected_tasks": self.registry.assignment_tasks(SERVICE, day.isoformat()),
        }

    def exchange(self, second=SECOND):
        return [self.change(day, task, old, new)
                for day, old, new in ((FIRST, "A", "B"), (second, "B", "A"))
                for task in (MAIN, DUTY)]

    def assign(self, changes, *, actor=ADMIN, expected=None):
        return asyncio.run(replacement.assign_replacement_batch(
            self.bot, self.registry, self.registry.get_service(SERVICE), changes,
            actor_id=actor, admin_actor_id=ADMIN, logger=MagicMock(), report_limit=4096,
            expected_together=expected, cancel_replacement_close=self.cancel,
        ))

    def poll(self, started_at=None):
        self.registry.create_replacement_poll(
            "poll", SERVICE, SECOND.isoformat(), DUTY, "B", IDS["B"], CHAT, 7, None,
            "2026-11-07T10:00:00+00:00", started_at=started_at,
        )

    def test_strict_final_assignments_one_announcement_and_poll_stop(self):
        self.poll()
        changes = self.exchange()
        changes = changes[::2] + changes[1::2]
        self.registry.on_change = MagicMock()
        with patch.object(replacement, "refresh_admin_reports", AsyncMock(return_value=True)) as refresh:
            self.assertTrue(self.assign(changes))
        self.registry.on_change.assert_called_once()
        self.assertEqual(refresh.await_count, 4)
        self.assertTrue(self.registry.get_replacement_poll("poll")["filled"])
        self.bot.stop_poll.assert_awaited_once_with(CHAT, 7)
        self.cancel.assert_called_once_with("poll")
        for day, person in ((FIRST, "B"), (SECOND, "A")):
            self.assertEqual(self.registry.effective_assignments(SERVICE, day.isoformat()),
                             {MAIN: [person], TEAM: ["C"], DUTY: [person]})
            for task in (MAIN, DUTY):
                self.assertEqual(self.registry.get_confirmation(SERVICE, day.isoformat(), task, IDS[person]),
                                 "confirmed")
        targets = [call.args[0] for call in self.bot.send_message.await_args_list]
        self.assertCountEqual(targets, [CHAT, ADMIN, 501, 501, 502, 502])
        group = next(call.args[1] for call in self.bot.send_message.await_args_list if call.args[0] == CHAT)
        self.assertEqual(group.count("вместо"), 4)
        self.assertIn("tg://user?id=502", group)
        self.assertEqual(group.count("01.11.2026"), 1)
        self.assertEqual(group.count("08.11.2026"), 1)
        self.assertEqual(group.partition("08.11.2026")[0].count("вместо"), 2)
        self.assertEqual(self.registry.pending_replacement_notices(), [])
        self.assertFalse(self.assign(changes))
        self.assertEqual(self.bot.send_message.await_count, len(targets))

    def test_each_month_uses_its_own_approved_rules(self):
        self.approve("preferred", month=12)
        changes = self.exchange(date(2026, 12, 6))
        with self.assertRaisesRegex(ValueError, "не входит в смену"):
            self.assign(changes[::2])
        self.bot.send_message.assert_not_awaited()
        self.assertTrue(self.assign(changes[:3]))
        self.assertEqual(self.registry.effective_assignments(SERVICE, "2026-12-06")[DUTY], ["B"])

    def test_admin_service_heading_overflows_but_group_still_gets_one_message(self):
        self.approve("preferred")
        prefix = f"✅ Замены в графике\n\n{FIRST:%d.%m.%Y}\n{MAIN}: "
        count, remainder = divmod(4092 - visible_units(prefix + " вместо A"), 2)
        alias = "🌿" * count + "B" * remainder
        self.registry.bind_service_member(ADMIN, SERVICE, "B", IDS["B"], tasks=[MAIN, DUTY])
        self.registry.bind_service_member(ADMIN, SERVICE, alias, IDS["B"], tasks=[MAIN, DUTY])
        change = self.change(FIRST, MAIN, "A", "B")
        change["substitute"]["name"] = alias
        self.assertTrue(self.assign([change]))
        sent = self.bot.send_message.await_args_list
        self.assertEqual(sum(call.args[0] == CHAT for call in sent), 1)
        parts = [call.args[1] for call in sent if call.args[0] == ADMIN]
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(visible_units(part) <= 4096 for part in parts))
        heading = self.registry.get_service(SERVICE)["name"]
        self.assertEqual("\n".join(parts), f"{heading}\n{prefix}{alias} вместо A")
        self.assertEqual(self.registry.pending_replacement_notices(), [])

    def test_assigned_roster_name_precedes_another_persons_saved_alias(self):
        people = [{"key": name, "name": name, "tasks": [MAIN], "telegram_id": number}
                  for number, name in enumerate(("A", "B", "X", "C"), 501)]
        chain = [
            {"task": MAIN, "old_name": "A", "new_name": "B", "telegram_id": 503},
            {"task": MAIN, "old_name": "B", "new_name": "C", "telegram_id": 504},
        ]
        for original, expected in ((["A", "B"], ["X", "C"]), (["A"], ["C"])):
            with self.subTest(original=original):
                result = schedule_plan._apply_assignment_replacements(
                    {MAIN: original}, chain, people, keyed=True,
                )
                self.assertEqual(result[MAIN], expected)

    def approve_sound(self, assigned):
        service, task, day = "sound", "звук", FIRST.isoformat()
        for name in IDS:
            self.registry.bind_service_member(ADMIN, service, name, IDS[name], tasks=[task])
        slots = {day: {task: assigned}}
        self.registry.save_schedule_draft(
            service, day[:7], run_id=None, dates=[day], tasks=self.registry.plan_tasks(service),
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(ADMIN, service, day[:7], slots, chat_id=None, message_id=None)
        return service, task, day

    def test_external_volunteer_can_be_replaced_despite_namesake_on_another_task(self):
        service, task, day = self.approve_sound(["B"])
        self.registry.set_service_member_tasks(ADMIN, service, "A", ["сборка"])
        self.registry.set_replacement(service, day, task, "B", "A", 999, "", "poll", ADMIN)
        option, = replacement_options.build_options(
            self.registry, service, FIRST, task, "A", {"name": "C", "telegram_id": IDS["C"]},
            [ServiceEvent(service, FIRST, (ServiceAssignment(task, "A"),))],
        )
        self.assertIsNone(option["error"])
        change, = option["changes"]
        self.assertEqual(change["old_telegram_id"], 999)
        self.assertEqual(self.registry.validate_replacement_batch(service, [change])[day][task], ["C"])
        args = (service, day, task, "A", "C", IDS["C"], "", "admin", ADMIN)
        self.assertFalse(self.registry.set_replacement(
            *args, expect_current=True, old_telegram_id=IDS["A"],
        ))
        self.assertTrue(self.registry.set_replacement(
            *args, expect_current=True, old_telegram_id=change["old_telegram_id"],
        ))
        self.assertEqual(self.registry.effective_assignments(service, day, keyed=True)[task], ["C"])

    def test_external_volunteer_and_assigned_namesake_remain_ambiguous(self):
        service, task, day = self.approve_sound(["B"])
        self.registry.set_replacement(service, day, task, "B", "A", 999, "", "poll", ADMIN)
        # A legacy approval may also assign the roster member under the same key.
        with self.registry._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_json=? WHERE service_id=? AND month=?",
                       (json.dumps({day: {task: ["A", "B"]}}), service, day[:7]))
        self.assertFalse(self.registry.set_replacement(
            service, day, task, "A", "C", IDS["C"], "", "admin", ADMIN,
            expect_current=True, old_telegram_id=999,
        ))
        self.assertEqual(len(self.registry.list_replacements(service, day)), 1)

    def test_roster_name_cannot_shadow_another_assignees_saved_alias(self):
        service, task, day = self.approve_sound(["A", "D"])
        self.registry.set_replacement(service, day, task, "A", "B", IDS["C"], "", "admin", ADMIN)
        self.assertEqual(self.registry.effective_assignments(service, day)[task], ["B", "D"])
        self.assertEqual(self.registry.effective_assignments(service, day, keyed=True)[task], ["C", "D"])
        change = {"event_date": FIRST, "task": task, "old_name": "D",
                  "substitute": {"name": "B", "telegram_id": IDS["B"]}}
        self.assertTrue(self.registry.replacement_assignment_errors(
            service, day, task, "D", "B", telegram_id=IDS["B"],
        ))
        with self.assertRaisesRegex(ValueError, "другой человек"):
            self.registry.set_replacement_batch(service, [change], actor_id=ADMIN)
        with self.assertRaisesRegex(ValueError, "другой человек"):
            self.registry.set_replacement(service, day, task, "D", "B", IDS["B"], "", "admin", ADMIN)
        self.assertEqual(len(self.registry.list_replacements(service, day)), 1)

    def test_poll_and_single_writer_cannot_shadow_another_assignees_roster_name(self):
        service, task, day = self.approve_sound(["A", "B"])
        poll = {"poll_id": "test", "service_id": service, "task": task, "event_date": day,
                "old_name": "A", "old_telegram_id": IDS["A"]}
        outsider = {"telegram_id": 599, "can": True, "full_name": "B", "username": ""}
        with patch.object(self.registry, "list_poll_answers", return_value=[outsider]):
            self.assertIsNone(replacement.choose_volunteer(self.registry, poll))
        with self.assertRaisesRegex(ValueError, "другой человек"):
            self.registry.set_replacement(service, day, task, "A", "B", IDS["C"], "", "admin", ADMIN)
        # A legacy per-task binding can still have a different name from
        # the roster. A registered alias must not displace another assignee.
        with self.registry._connection() as db:
            db.execute("DELETE FROM responsible_contacts WHERE service_id=? AND task=? AND name='C'",
                       (service, task))
            db.execute("UPDATE responsible_contacts SET telegram_id=? "
                       "WHERE service_id=? AND task=? AND name='B'", (IDS["C"], service, task))
        change = {"event_date": FIRST, "task": task, "old_name": "A",
                  "substitute": {"name": "B", "telegram_id": IDS["C"]}}
        with self.assertRaisesRegex(ValueError, "другой человек"):
            self.registry.set_replacement_batch(service, [change], actor_id=ADMIN)
        self.assertEqual(self.registry.list_replacements(service, day), [])

    def test_existing_replacement_spelling_resolves_to_roster_key_in_next_exchange(self):
        self.approve("preferred")
        self.registry.set_replacement(
            SERVICE, SECOND.isoformat(), MAIN, "B", "Подмена", IDS["A"], "", "admin", ADMIN,
        )
        change = self.change(SECOND, MAIN, "A", "B")
        change["old_name"] = "Подмена"
        self.assertTrue(self.assign([change]))
        for keyed in (True, False):
            assigned = self.registry.effective_assignments(SERVICE, SECOND.isoformat(), keyed=keyed)
            self.assertEqual(assigned[MAIN], ["B"])

    def test_bound_task_alias_is_valid_but_unverified_spelling_cannot_inherit_skills(self):
        self.registry.bind_service_member(ADMIN, SERVICE, "B", IDS["B"], tasks=[MAIN, DUTY])
        self.registry.bind_service_member(ADMIN, SERVICE, "B-alt", IDS["B"], tasks=[MAIN, DUTY])
        self.approve("preferred")
        people = self.registry.readiness_people(SERVICE)
        self.assertEqual(next(p["name"] for p in people if p["telegram_id"] == IDS["B"]), "B")
        person = self.registry.service_person(SERVICE, IDS["B"], MAIN)
        self.assertEqual(person["name"], "B-alt")
        plan = self.registry.get_schedule_plan(SERVICE, "2026-11")
        options = replacement_options.build_options(
            self.registry, SERVICE, FIRST, MAIN, "A", person, schedule_plan.plan_events(plan, people),
        )
        self.assertEqual([o["error"] for o in options], [None] * 4)
        changes = options[-1]["changes"]
        forged = {**changes[0], "substitute": {**person, "name": "unverified"}}
        with self.assertRaisesRegex(ValueError, "аккаунт"):
            self.assign([forged])
        self.assertTrue(self.assign(changes))
        self.assertEqual(self.registry.effective_assignments(SERVICE, FIRST.isoformat(), keyed=True)[MAIN], ["B"])

    def test_second_date_stale_or_stale_poll_does_not_change_first_date(self):
        changes = self.exchange()
        changes[-1]["expected_assignments"][TEAM] = []
        self.assertFalse(self.assign(changes))
        self.poll(started_at="2025-01-01T10:00:00+00:00")
        self.assertFalse(self.assign(self.exchange()))
        self.assertFalse(self.registry.get_replacement_poll("poll")["filled"])
        self.assertEqual(self.registry.list_replacements(SERVICE, FIRST.isoformat()), [])
        self.bot.send_message.assert_not_awaited()
        self.bot.stop_poll.assert_not_awaited()

    def test_retire_obsolete_manual_request_without_claiming_live_poll_until_reconfirmation(self):
        self.registry.create_replacement_poll(
            "manual", SERVICE, FIRST.isoformat(), MAIN, "A", IDS["A"], 0, 0, None,
            "2026-10-31T10:00:00+00:00", status="closed",
        )
        self.approve("required")
        self.poll()
        with self.assertRaisesRegex(ValueError, "устарел.*подтвердите"):
            self.assign(self.exchange())
        self.assertTrue(self.registry.get_replacement_poll("manual")["filled"])
        self.assertFalse(self.registry.get_replacement_poll("poll")["filled"])
        self.assertEqual(self.registry.list_replacements(SERVICE, FIRST.isoformat()), [])
        self.assertEqual(self.registry.pending_replacement_notices(), [])
        self.bot.send_message.assert_not_awaited()
        self.bot.stop_poll.assert_not_awaited()
        self.assertTrue(self.assign(self.exchange()))
        self.bot.stop_poll.assert_awaited_once_with(CHAT, 7)

    def test_old_binding_and_new_binding_are_checked_even_when_names_do_not_change(self):
        self.approve("preferred")
        change = self.change(FIRST, MAIN, "A", "B")
        self.registry.set_responsible_contact(ADMIN, SERVICE, MAIN, "A", 800)
        self.assertFalse(self.assign([change]))
        self.registry.sync_service_rosters({SERVICE: [RosterMember("E", (MAIN,))]})
        change = self.change(SECOND, MAIN, "B", "A")
        change["substitute"] = {"name": "E", "telegram_id": None}
        self.registry.validate_replacement_batch(SERVICE, [change])
        self.registry.set_responsible_contact(ADMIN, SERVICE, MAIN, "E", 801)
        with self.assertRaisesRegex(ValueError, "аккаунт"):
            self.assign([change])
        self.bot.send_message.assert_not_awaited()

    def test_recheck_permissions_skills_duplicates_and_together(self):
        with self.assertRaises(PermissionError):
            self.assign(self.exchange(), actor=999)
        with self.assertRaises(StaleTogetherConfirmation):
            self.assign(self.exchange(), expected={"2026-11": "expired"})
        with self.assertRaisesRegex(ValueError, "допуска"):
            self.assign([self.change(FIRST, MAIN, "A", "B"), self.change(FIRST, DUTY, "A", "C")])
        with self.assertRaisesRegex(ValueError, "разными"):
            self.assign([self.change(FIRST, MAIN, "A", "C")])
        with self.assertRaisesRegex(ValueError, "дважды"):
            self.assign(self.exchange() * 2)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.registry.list_replacements(SERVICE, FIRST.isoformat()), [])

    def test_storage_failure_rolls_back_assignments_requests_confirmations_and_outbox(self):
        self.poll()
        with self.registry._connection() as db:
            db.execute("""
                CREATE TRIGGER fail_second BEFORE INSERT ON service_replacements
                WHEN NEW.event_date = '2026-11-08'
                BEGIN SELECT RAISE(ABORT, 'second'); END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second"):
            self.assign(self.exchange())
        self.assertFalse(self.registry.get_replacement_poll("poll")["filled"])
        self.assertIsNone(self.registry.get_confirmation(SERVICE, FIRST.isoformat(), MAIN, IDS["B"]))
        self.assertEqual(self.registry.list_replacements(SERVICE, FIRST.isoformat()), [])
        self.assertEqual(self.registry.pending_replacement_notices(), [])
        self.assertEqual(self.registry.pending_replacement_poll_stops(), [])
        self.bot.send_message.assert_not_awaited()
        self.bot.stop_poll.assert_not_awaited()

    def test_delayed_summary_is_invalidated_by_change_to_last_entry(self):
        self.approve("preferred")
        with patch.object(replacement, "deliver_replacement_notices", AsyncMock(return_value=[])):
            self.assertTrue(self.assign(self.exchange()))
        self.registry.set_replacement(SERVICE, SECOND.isoformat(), DUTY, "A", "D", IDS["D"], "", "admin", ADMIN)
        asyncio.run(replacement.deliver_replacement_notices(self.bot, self.registry, MagicMock()))
        recipients = [call.args[0] for call in self.bot.send_message.await_args_list]
        self.assertCountEqual(recipients, [501, 502, 502])
        self.assertEqual(self.registry.pending_replacement_notices(), [])

    def test_max_gets_only_final_month_snapshot(self):
        code = self.registry.issue_max_link_code(ADMIN, SERVICE)
        self.registry.redeem_max_link_code(code, -9001, "MAX")
        with self.registry._connection() as db:
            signature, assignments, _ = self.registry._max_replacement_snapshot(db, SERVICE, "2026-11")
            db.execute("INSERT INTO max_schedule_publications VALUES (?, ?, ?, ?)",
                       (SERVICE, "2026-11", signature, json.dumps(assignments)))
        self.assertTrue(self.assign(self.exchange()))
        messages = [row for row in self.registry.pending_max_messages(SERVICE) if row["replacement_json"]]
        self.assertEqual(len(messages), 1)
        final = json.loads(messages[0]["replacement_json"])["assignments"]
        self.assertEqual(final[FIRST.isoformat()][DUTY], ["B"])
        self.assertEqual(final[SECOND.isoformat()][MAIN], ["A"])

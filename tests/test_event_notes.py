import asyncio
import hashlib
import html
import logging
import re
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import DeleteMessage

from bot import app, handlers, schedule_plan
from bot.event_notes import (
    EventNoteResolutionError, resolve_event_note, send_scheduled_event_notes,
    source_sunday_for_event,
)
from bot.group_send import group_message_reference
from bot.service_registry import ServiceRegistry
from bot.ui import plain_text, render_screen_chunks, visible_units


LOG = logging.getLogger("test-event-notes")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


class EventNotesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.registry = ServiceRegistry(self.path / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10002, enabled=True)
        self.registry.set_responsible_contact(1001, "sound", "звук", "A", 501)

    def note(self, sunday="2026-11-01", targets=None):
        return self.registry.save_event_note_draft(
            1001, sunday, "После собрания общение <в зале>.", targets,
        )

    def plan(self, sunday="2026-11-01", offset=0, task="звук",
             service_id="sound", person="A", chat_id=None, message_id=None):
        slots = {sunday: {task: [person]}}
        tasks = [{"name": task, "needed": 1, "max": 1, "day": offset}]
        self.registry.save_schedule_draft(
            service_id, sunday[:7], run_id=None, dates=[sunday],
            tasks=tasks, slots=slots, last_served={},
        )
        return self.registry.approve_schedule_plan(
            1001, service_id, sunday[:7], slots,
            chat_id=chat_id, message_id=message_id,
            approved_slot_days={sunday: {task: {person: offset}}},
        )

    def test_draft_published_snapshot_targets_and_unpublish(self):
        draft = self.note(targets=["sound"])
        self.assertEqual(self.registry.resolve_event_note("sound", "2026-11-01"), "")
        published = self.registry.publish_event_note(
            1001, "2026-11-01", expected_revision=draft["revision"],
        )
        self.assertEqual(self.registry.resolve_event_note("sound", "2026-11-01"), draft["draft_body"])
        self.assertEqual(self.registry.resolve_event_note("kitchen", "2026-11-01"), "")
        changed = self.registry.save_event_note_draft(
            1001, "2026-11-01", "Новый черновик", None,
            expected_revision=published["revision"],
        )
        self.assertEqual(self.registry.resolve_event_note("sound", "2026-11-01"), draft["draft_body"])
        self.registry.publish_event_note(1001, "2026-11-01", expected_revision=changed["revision"])
        self.assertEqual(self.registry.resolve_event_note("kitchen", "2026-11-01"), "Новый черновик")
        self.registry.unpublish_event_note(1001, "2026-11-01")
        self.assertEqual(self.registry.resolve_event_note("sound", "2026-11-01"), "")
        self.assertEqual(self.registry.get_event_note("2026-11-01")["draft_body"], "Новый черновик")

    def test_permissions_revision_and_reinitialization(self):
        draft = self.note()
        for change in (
            lambda: self.registry.save_event_note_draft(501, "2026-11-01", "text"),
            lambda: self.registry.publish_event_note(501, "2026-11-01"),
            lambda: self.registry.unpublish_event_note(501, "2026-11-01"),
        ):
            with self.assertRaises(PermissionError):
                change()
        self.registry.publish_event_note(1001, "2026-11-01")
        for change in (
            lambda: self.registry.publish_event_note(1001, "2026-11-01", expected_revision=draft["revision"]),
            lambda: self.registry.save_event_note_draft(
                1001, "2026-11-01", "stale", expected_revision=draft["revision"],
            ),
            lambda: self.registry.unpublish_event_note(1001, "2026-11-01", expected_revision=draft["revision"]),
        ):
            with self.assertRaisesRegex(ValueError, "изменилась"):
                change()
        self.registry.initialize(1001, -10001)
        self.assertTrue(self.registry.get_event_note("2026-11-01")["published"])

    def test_invalid_input_and_long_unicode_are_safe(self):
        for text in ("", " ", "a\0b", "a\tb", "a\x85b", "x" * 2001):
            with self.subTest(text=repr(text[:10])), self.assertRaises(ValueError):
                self.registry.save_event_note_draft(1001, "2026-11-01", text)
        for sunday in ("2026-11-02", "20261101", "bad"):
            with self.assertRaises(ValueError):
                self.note(sunday)
        for targets in ([], ["missing"]):
            with self.assertRaises(ValueError):
                self.note(targets=targets)
        self.registry.save_event_note_draft(1001, "2026-11-01", "🙂" * 2000)
        for chunk in render_screen_chunks("🙂" * 2000, limit=1000):
            self.assertLessEqual(visible_units(
                re.sub(r"</?b>|</?code>", "", html.unescape(chunk)),
            ), 1000)

    def test_only_approved_event_sunday_is_used_across_year_boundary(self):
        self.note("2027-01-03")
        self.registry.publish_event_note(1001, "2027-01-03")
        moment = date(2026, 12, 31)
        self.assertEqual(resolve_event_note(self.registry, "sound", moment, "звук"), "")
        self.plan("2027-01-03", -3)
        self.assertEqual(source_sunday_for_event(self.registry, "sound", moment, "звук"), "2027-01-03")
        self.assertIn("После собрания", resolve_event_note(self.registry, "sound", moment, "звук"))
        self.assertIn("После собрания", resolve_event_note(self.registry, "sound", moment))
        self.assertEqual(resolve_event_note(self.registry, "sound", moment, "другое"), "")
        # Current settings and a later draft never move the approved snapshot.
        self.registry.set_service_member_day(1001, "sound", "A", 2)
        self.assertEqual(source_sunday_for_event(self.registry, "sound", moment, "звук"), "2027-01-03")

    def test_explicit_source_week_resolves_note_without_event_on_anchor(self):
        self.note("2027-01-03")
        self.registry.publish_event_note(1001, "2027-01-03")
        self.plan("2027-01-03", -3)
        anchor = date(2026, 12, 30)
        self.assertEqual(resolve_event_note(self.registry, "sound", anchor), "")
        self.assertIn("После собрания", resolve_event_note(
            self.registry, "sound", anchor, source_sunday="2027-01-03",
        ))

    def test_ambiguous_event_is_reported_instead_of_guessing(self):
        self.plan("2026-11-29", 6)
        self.plan("2026-12-06", -1, "сборка")
        with self.assertRaises(EventNoteResolutionError):
            resolve_event_note(self.registry, "sound", date(2026, 12, 5))
        self.assertEqual(source_sunday_for_event(
            self.registry, "sound", date(2026, 12, 5), "звук",
        ), "2026-11-29")

    def test_personal_event_source_ignores_other_weeks_assignee(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "B", 502,
        )
        self.plan("2026-11-29", 1, person="A")
        self.plan("2026-12-06", -6, person="B")
        event_day = date(2026, 11, 30)

        with self.assertRaises(EventNoteResolutionError):
            source_sunday_for_event(
                self.registry, "sound", event_day, "звук",
            )
        self.assertEqual(
            source_sunday_for_event(
                self.registry, "sound", event_day, "звук", telegram_id=501,
            ),
            "2026-11-29",
        )
        self.assertEqual(
            source_sunday_for_event(
                self.registry, "sound", event_day, "звук", telegram_id=502,
            ),
            "2026-12-06",
        )

    def test_personal_event_source_keeps_assignment_key_for_namesakes(self):
        self.plan("2026-11-01")
        people = [
            {"key": "A", "name": "A", "telegram_id": 501, "tasks": ["звук"]},
            {"key": "A-copy", "name": "A", "telegram_id": 502, "tasks": ["звук"]},
        ]
        with patch.object(self.registry, "readiness_people", return_value=people):
            self.assertEqual(
                source_sunday_for_event(
                    self.registry, "sound", date(2026, 11, 1), "звук",
                    telegram_id=501,
                ),
                "2026-11-01",
            )
            self.assertIsNone(source_sunday_for_event(
                self.registry, "sound", date(2026, 11, 1), "звук",
                telegram_id=502,
            ))

    def test_single_day_office_reminders_and_report_keep_actual_personal_date(self):
        from bot.excel_parser import RosterMember
        from bot.admin_report import report_text
        service_id = "office_cleaning"
        task = "Уборка в офисе"
        self.registry.set_group_chat(1001, service_id, -10003, enabled=True)
        self.registry.sync_service_rosters({service_id: [RosterMember("A", (task,))]})
        self.registry.set_responsible_contact(1001, service_id, task, "A", 501)
        self.registry.set_service_member_day(1001, service_id, "A", -3)
        sunday = "2026-12-20"
        slots = {sunday: {task: ["A"]}}
        self.registry.save_schedule_draft(
            service_id, "2026-12", run_id=None, dates=[sunday],
            tasks=[{"name": task, "needed": 1, "max": 1, "day": None}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, service_id, "2026-12", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {task: {"A": -3}}},
            approved_fixed_days={},
        )
        self.registry.set_user_notifications_enabled(501, service_id, True)
        text_id = self.registry.ensure_user_text(501, service_id, task)
        rule = self.registry.add_schedule(
            text_id, 0, "10:00", origin="user", body="{sunday_date}",
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")

        async def run():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({task: ["A"]}, True)),
            ):
                await app._process_user_reminder_schedule(
                    bot, credentials, self.path, ZoneInfo("UTC"), self.registry,
                    rule["id"], LOG, LOG, run_date=date(2026, 12, 17),
                )
        asyncio.run(run())
        message = next(call.args[1] for call in bot.send_message.await_args_list if call.args[0] == 501)
        self.assertIn("17.12.2026", message)
        self.assertNotIn("20.12", message)
        self.assertEqual(message.splitlines()[0],
                         "<b>🔔 Уборка в офисе · 17.12.2026</b>")
        self.registry.set_service_task_schedule_label(1001, service_id, task, True)
        rule = self.registry.add_schedule(
            text_id, 0, "11:00", origin="user", body="{sunday_date}",
        )
        asyncio.run(run())
        shown_message = bot.send_message.await_args_list[-1].args[1]
        self.assertIn("Уборка в офисе · Уборка в офисе · 17.12.2026", shown_message)
        report = report_text(
            self.registry, self.registry.get_service(service_id), date(2026, 12, 20),
            {"2026-12-17": {task: {"names": ["A"], "is_informational": False}}},
            1001, 4000, source_sunday=sunday,
        )
        self.assertIn("17.12 (чт)", plain_text(report))
        self.assertNotIn("20.12 (вс) – 20.12 (вс)", report)

    def test_single_day_replacement_deduplicates_group_lines_but_keeps_period_roles(self):
        from bot.excel_parser import RosterMember
        service_id = "office_cleaning"
        task = "Уборка в офисе"
        self.registry.set_group_chat(1001, service_id, -10003, enabled=True)
        self.registry.sync_service_rosters({service_id: [
            RosterMember("A", (task,)), RosterMember("B", (task,)),
        ]})
        self.registry.set_responsible_contact(1001, service_id, task, "A", 501)
        self.registry.set_responsible_contact(1001, service_id, task, "B", 502)
        sunday = "2026-12-20"
        slots = {sunday: {task: ["A", "B"]}}
        for window in (None, [-1, 1]):
            with self.subTest(window=window):
                with self.registry._connection() as db:
                    db.execute("DELETE FROM service_replacements WHERE service_id=?", (service_id,))
                task_info = {"name": task, "needed": 1, "max": 2, "day": None}
                offset = 0
                if window:
                    task_info.update(window=window, default_day=window[0])
                    offset = window[0]
                self.registry.save_schedule_draft(
                    service_id, "2026-12", run_id=None, dates=[sunday],
                    tasks=[task_info], slots=slots, last_served={},
                )
                self.registry.approve_schedule_plan(
                    1001, service_id, "2026-12", slots, chat_id=None, message_id=None,
                    approved_slot_days={sunday: {task: {"A": offset, "B": offset}}},
                    approved_fixed_days={sunday: {task: {"A": offset}}},
                )
                actual_day = date(2026, 12, 20) + timedelta(days=offset)
                self.registry.set_replacement(
                    service_id, actual_day.isoformat(), task, "A", "B",
                    502, "", "admin", 1001,
                )
                snapshot = schedule_plan.approved_range_week(
                    self.registry, service_id, date(2026, 12, 20),
                )
                text = app._range_group_assignment_text(
                    self.registry, service_id, date(2026, 12, 20), snapshot, {},
                )
                if window is None:
                    self.assertEqual(text.splitlines(), ["• B — 20.12 (вс)"])
                    self.assertEqual(app._range_group_assignment_text(
                        self.registry, service_id, date(2026, 12, 20), snapshot, {},
                        covered={(service_id, task, "B", actual_day, actual_day)},
                    ), "")
                else:
                    self.assertEqual(len(text.splitlines()), 2)
                    self.assertIn("• B — 19.12 (сб)", text)
                    self.assertIn("• B — 19.12 (сб) – 21.12 (пн)", text)

    def test_personal_reminders_resolve_overlapping_ranges_per_participant(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "B", 502,
        )
        rule_ids = []
        for sunday, name, window, offset in (
            ("2026-11-29", "A", [5, 6], 6),
            ("2026-12-06", "B", [-1, 0], -1),
        ):
            slots = {sunday: {"звук": [name]}}
            tasks = [{
                "name": "звук", "needed": 1, "max": 1,
                "window": window, "default_day": window[0],
            }]
            self.registry.save_schedule_draft(
                "sound", sunday[:7], run_id=None, dates=[sunday],
                tasks=tasks, slots=slots, last_served={},
            )
            self.registry.approve_schedule_plan(
                1001, "sound", sunday[:7], slots,
                chat_id=None, message_id=None,
                approved_slot_days={
                    sunday: {"звук": {name: offset}},
                },
            )
            self.registry.set_user_notifications_enabled(
                501 if name == "A" else 502, "sound", True,
            )
            text_id = self.registry.ensure_user_text(
                501 if name == "A" else 502, "sound", "звук",
            )
            rule = self.registry.add_schedule(
                text_id, 0, "10:00", origin="user", body="{sunday_date}",
            )
            rule_ids.append(rule["id"])

        event_day = date(2026, 12, 5)
        self.assertEqual(source_sunday_for_event(
            self.registry, "sound", event_day, "звук", telegram_id=501,
        ), "2026-11-29")
        self.assertEqual(source_sunday_for_event(
            self.registry, "sound", event_day, "звук", telegram_id=502,
        ), "2026-12-06")
        bot = SimpleNamespace(send_message=AsyncMock())
        credentials = SimpleNamespace(
            admin_tg_id=1001, yandex_public_url="unused",
        )

        async def run():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["A", "B"]}, True)),
            ):
                for rule_id in rule_ids:
                    await app._process_user_reminder_schedule(
                        bot, credentials, self.path, ZoneInfo("UTC"),
                        self.registry, rule_id, LOG, LOG,
                        run_date=event_day,
                    )

        asyncio.run(run())
        messages = {
            call.args[0]: call.args[1]
            for call in bot.send_message.await_args_list
        }
        self.assertIn("04.12 (пт) – 05.12 (сб)", messages[501])
        self.assertIn("05.12 (сб) – 06.12 (вс)", messages[502])

    def test_personal_range_replacement_keeps_exact_and_window_dates_consistent(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "B", 502,
        )
        self.registry.set_user_notifications_enabled(502, "sound", True)
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["A", "B"]}}
        tasks = [{
            "name": "звук", "needed": 1, "max": 1,
            "window": [-3, 1], "default_day": -3,
        }]
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"A": -5, "B": -3}}},
            approved_fixed_days={sunday: {"звук": {"A": -5}}},
        )
        self.registry.set_replacement(
            "sound", "2026-10-27", "звук", "A", "B",
            502, "", "admin", 1001,
        )
        text_id = self.registry.ensure_user_text(502, "sound", "звук")
        rule = self.registry.add_schedule(
            text_id, 0, "10:00", origin="user", body="{sunday_date}",
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        credentials = SimpleNamespace(
            admin_tg_id=1001, yandex_public_url="unused",
        )

        async def run():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["B"]}, True)),
            ):
                for event_day in (date(2026, 10, 27), date(2026, 10, 29)):
                    await app._process_user_reminder_schedule(
                        bot, credentials, self.path, ZoneInfo("UTC"),
                        self.registry, rule["id"], LOG, LOG, run_date=event_day,
                    )

        asyncio.run(run())
        messages = [
            call.args[1] for call in bot.send_message.await_args_list
            if call.args[0] == 502
        ]
        self.assertEqual(len(messages), 2)
        self.assertIn(
            "<b>🔔 Звук · звук · 27.10.2026</b>\n27.10.2026",
            messages[0],
        )
        self.assertIn(
            "<b>🔔 Звук · звук · 29.10 (чт) – 02.11 (пн)</b>\n"
            "29.10 (чт) – 02.11 (пн)",
            messages[1],
        )

    def test_flexible_replacement_does_not_make_personal_assignment_fixed(self):
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "B", 502,
        )
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "C", 503,
        )
        self.registry.set_user_notifications_enabled(503, "sound", True)
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["A", "B"]}}
        tasks = [{
            "name": "звук", "needed": 1, "max": 1,
            "window": [-5, 1], "default_day": -5,
        }]
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"A": -5, "B": -5}}},
            approved_fixed_days={sunday: {"звук": {"A": -5}}},
        )
        self.registry.set_replacement(
            "sound", "2026-10-27", "звук", "B", "C",
            503, "", "admin", 1001,
        )
        text_id = self.registry.ensure_user_text(503, "sound", "звук")
        rule = self.registry.add_schedule(
            text_id, 0, "10:00", origin="user", body="{sunday_date}",
        )
        bot = SimpleNamespace(send_message=AsyncMock())
        credentials = SimpleNamespace(
            admin_tg_id=1001, yandex_public_url="unused",
        )

        async def run():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["C"]}, True)),
            ):
                await app._process_user_reminder_schedule(
                    bot, credentials, self.path, ZoneInfo("UTC"),
                    self.registry, rule["id"], LOG, LOG,
                    run_date=date(2026, 10, 27),
                )

        asyncio.run(run())
        message = next(
            call.args[1] for call in bot.send_message.await_args_list
            if call.args[0] == 503
        )
        self.assertIn(
            "<b>🔔 Звук · звук · 27.10 (вт) – 02.11 (пн)</b>",
            message,
        )

    def test_publishing_never_changes_delivery_marks(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.mark_group_reminder_delivered(reminder["id"], "2026-11-01", "group:-10002")
        self.note()
        self.registry.publish_event_note(1001, "2026-11-01")
        self.registry.unpublish_event_note(1001, "2026-11-01")
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder["id"], "2026-11-01", "group:-10002",
        ))

    def test_scheduled_note_is_independent_and_sent_once_per_target(self):
        self.registry.set_group_chat(1001, "kitchen", -10003, enabled=True)
        self.note(targets=["sound", "kitchen"])
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")
        self.plan()
        self.assertEqual(self.registry.resolve_event_note(
            "sound", "2026-11-01", include_scheduled=False), "")
        self.assertEqual(self.registry.resolve_event_note("sound", "2026-11-01"),
                         "После собрания общение <в зале>.")
        self.assertEqual(resolve_event_note(
            self.registry, "sound", date(2026, 11, 1),
            template="{event_notes}", include_scheduled=False,
        ), "")
        bot = SimpleNamespace(send_message=AsyncMock())
        notify = AsyncMock()
        async def tick(now):
            await send_scheduled_event_notes(bot, self.registry, now, LOG, notify)
        asyncio.run(tick(datetime(2026, 10, 30, 18, 59, tzinfo=ZoneInfo("Europe/Moscow"))))
        self.assertEqual(bot.send_message.await_count, 0)
        now = datetime(2026, 10, 30, 19, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        asyncio.run(tick(now))
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual({call.args[0] for call in bot.send_message.await_args_list},
                         {-10002, -10003})
        asyncio.run(tick(now + timedelta(minutes=1)))
        self.assertEqual(bot.send_message.await_count, 2)
        notify.assert_not_awaited()

    def test_scheduled_note_retry_and_unpublish(self):
        self.note(targets=["sound"])
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("failed")))
        notify = AsyncMock()
        now = datetime(2026, 10, 30, 19, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        self.assertFalse(self.registry.event_note_was_delivered("2026-11-01", "sound"))
        notify.assert_awaited_once()
        bot.send_message.side_effect = None
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        self.assertTrue(self.registry.event_note_was_delivered("2026-11-01", "sound"))
        self.registry.unpublish_event_note(1001, "2026-11-01")
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        self.assertEqual(bot.send_message.await_count, 2)

    def test_schedule_snapshot_legacy_and_validation(self):
        draft = self.note(targets=["sound"])
        self.registry.publish_event_note(1001, "2026-11-01")
        self.assertEqual(self.registry.resolve_event_note("sound", "2026-11-01"),
                         draft["draft_body"])
        for value in ("bad", "2026-11-02T00:00", "2026-10-30T19:00+03:00"):
            with self.assertRaises(ValueError):
                self.registry.set_event_note_send_at(1001, "2026-11-01", value)
        with self.assertRaises(PermissionError):
            self.registry.set_event_note_send_at(501, "2026-11-01", "2026-10-30T19:00")
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.assertIsNone(self.registry.get_event_note("2026-11-01")["published_send_at"])
        self.registry.publish_event_note(1001, "2026-11-01")
        self.assertEqual(self.registry.get_event_note("2026-11-01")["published_send_at"],
                         "2026-10-30T19:00")

    def test_missing_chat_does_not_block_other_targets_and_expires(self):
        self.registry.set_service_enabled(1001, "kitchen", True)
        self.note(targets=["sound", "kitchen"])
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")
        bot = SimpleNamespace(send_message=AsyncMock())
        notify = AsyncMock()
        now = datetime(2026, 10, 30, 19, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertEqual(bot.send_message.await_args.args[0], -10002)
        self.assertEqual(notify.await_args.args[1], "kitchen")
        self.assertFalse(self.registry.event_note_was_delivered("2026-11-01", "kitchen"))
        self.registry.set_group_chat(1001, "kitchen", -10003, enabled=True)
        asyncio.run(send_scheduled_event_notes(
            bot, self.registry, datetime(2026, 11, 2, 1, tzinfo=now.tzinfo), LOG, notify,
        ))
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("срок", notify.await_args.args[2])
        self.assertTrue(self.registry.event_note_expiry_alerted("2026-11-01", "kitchen"))
        count = notify.await_count
        asyncio.run(send_scheduled_event_notes(
            bot, self.registry, datetime(2026, 11, 3, 1, tzinfo=now.tzinfo), LOG, notify,
        ))
        self.assertEqual(notify.await_count, count)

    def test_long_outage_warns_once_for_all_service_note(self):
        self.note()
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")
        bot = SimpleNamespace(send_message=AsyncMock())
        notify = AsyncMock(return_value=True)
        now = datetime(2026, 11, 5, 12, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        notify.assert_awaited_once()
        self.assertIn("срок отправки прошёл", notify.await_args.args[2])
        bot.send_message.assert_not_awaited()
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        notify.assert_awaited_once()

    def test_all_services_expiry_alert_is_not_repeated_after_per_service_alerts(self):
        self.note()
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")
        bot = SimpleNamespace(send_message=AsyncMock())
        notify = AsyncMock(return_value=True)
        tz = ZoneInfo("Europe/Moscow")
        asyncio.run(send_scheduled_event_notes(
            bot, self.registry, datetime(2026, 11, 2, 1, tzinfo=tz), LOG, notify,
        ))
        initial = notify.await_count
        self.assertGreater(initial, 0)
        asyncio.run(send_scheduled_event_notes(
            bot, self.registry, datetime(2026, 11, 3, 1, tzinfo=tz), LOG, notify,
        ))
        self.assertEqual(notify.await_count, initial)
        self.assertTrue(self.registry.event_note_expiry_alerted("2026-11-01", "*"))

    def test_chat_change_during_previous_delivery_uses_new_chat(self):
        self.registry.set_group_chat(1001, "kitchen", -10003, enabled=True)
        self.note(targets=["sound", "kitchen"])
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")

        async def send(chat_id, text, **kwargs):
            if chat_id == -10003:
                self.registry.set_group_chat(1001, "sound", -10004, enabled=True)

        bot = SimpleNamespace(send_message=AsyncMock(side_effect=send))
        notify = AsyncMock()
        now = datetime(2026, 10, 30, 19, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, notify))
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list],
                         [-10003, -10004])

    def test_long_emoji_note_fits_single_telegram_message(self):
        self.registry.save_event_note_draft(1001, "2026-11-01", "🙂" * 2000, ["sound"])
        self.registry.set_event_note_send_at(1001, "2026-11-01", "2026-10-30T19:00")
        self.registry.publish_event_note(1001, "2026-11-01")
        bot = SimpleNamespace(send_message=AsyncMock())
        now = datetime(2026, 10, 30, 19, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        asyncio.run(send_scheduled_event_notes(bot, self.registry, now, LOG, AsyncMock()))
        self.assertEqual(bot.send_message.await_count, 1)
        text = bot.send_message.await_args.args[1]
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)

    def excel_notes(self):
        source = hashlib.sha256(b"unused").hexdigest()
        self.registry.save_schedule_notes(source, "test-digest", [
            ["assembly", "2026-11-01", "2я часть", "членское"],
            ["assembly", "2026-11-01", "Причастие", ""],
            ["assembly", "2026-11-08", "2я часть", "другая дата"],
            ["kitchen", "2026-11-01", "местная заметка", "не общая"],
        ])

    def test_excel_assembly_notes_fallback_preview_and_renderer_parity(self):
        self.plan()
        self.excel_notes()
        text = resolve_event_note(
            self.registry, "sound", date(2026, 11, 1),
            template="{event_notes}", public_url="unused",
        )
        self.assertIn("2я часть членское", text)
        self.assertIn("Причастие", text)
        self.assertNotIn("другая дата", text)
        self.assertNotIn("местная заметка", text)
        preview = self.preview()
        self.assertTrue(preview["has_data"])
        rendered = app._render_group_reminder(
            "{informational_notes}\n{event_notes}", {}, self.registry.get_service("sound"),
            {"звук": ["A"]}, {}, "01.11.2026", event_notes=text,
        )
        self.assertEqual(preview["text"], rendered)
        self.assertIn("2я часть членское", preview["text"])
        original = self.registry.get_schedule_notes
        reads = 0

        def fail_on_resolve(source):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise sqlite3.OperationalError("test")
            return original(source)

        with patch.object(self.registry, "get_schedule_notes", side_effect=fail_on_resolve):
            broken = self.preview()
        self.assertFalse(broken["has_data"])
        self.assertIn("Не удалось прочитать заметки", broken["error"])

    def test_published_note_adds_to_excel_and_preserves_audience(self):
        self.plan()
        self.excel_notes()
        self.note(targets=["sound"])
        unpublished = resolve_event_note(
            self.registry, "sound", date(2026, 11, 1), public_url="unused",
        )
        self.assertIn("членское", unpublished)
        self.assertNotIn("После собрания", unpublished)
        self.registry.publish_event_note(1001, "2026-11-01")
        sound_note = resolve_event_note(
            self.registry, "sound", date(2026, 11, 1), public_url="unused",
        )
        self.assertIn("членское", sound_note)
        self.assertIn("После собрания", sound_note)
        self.registry.set_service_enabled(1001, "kitchen", True)
        self.registry.set_responsible_contact(1001, "kitchen", "в смене", "K", 502)
        self.plan(task="в смене", service_id="kitchen", person="K")
        kitchen_note = resolve_event_note(
            self.registry, "kitchen", date(2026, 11, 1), public_url="unused",
        )
        self.assertIn("членское", kitchen_note)
        self.assertNotIn("После собрания", kitchen_note)
        self.registry.save_event_note_draft(1001, "2026-11-01", "Только для Кухни", ["kitchen"])
        self.registry.publish_event_note(1001, "2026-11-01")
        sound_note = resolve_event_note(
            self.registry, "sound", date(2026, 11, 1), public_url="unused",
        )
        self.assertIn("членское", sound_note)
        self.assertNotIn("Только для Кухни", sound_note)
        kitchen_note = resolve_event_note(
            self.registry, "kitchen", date(2026, 11, 1), public_url="unused",
        )
        self.assertIn("членское", kitchen_note)
        self.assertIn("Только для Кухни", kitchen_note)
        self.registry.unpublish_event_note(1001, "2026-11-01")
        self.assertIn("членское", resolve_event_note(
            self.registry, "sound", date(2026, 11, 1), public_url="unused",
        ))

    def test_excel_note_uses_source_sunday_not_shifted_day_and_requires_approval(self):
        self.excel_notes()
        self.assertEqual(resolve_event_note(
            self.registry, "sound", date(2026, 11, 1), public_url="unused",
        ), "")
        self.plan(offset=3)
        self.assertIn("членское", resolve_event_note(
            self.registry, "sound", date(2026, 11, 4), "звук", public_url="unused",
        ))
        self.assertEqual(resolve_event_note(
            self.registry, "sound", date(2026, 11, 4), "звук", public_url="another-source",
        ), "")
        with patch.object(self.registry, "get_schedule_notes", side_effect=AssertionError("not used")):
            self.assertEqual(resolve_event_note(
                self.registry, "sound", date(2026, 11, 4),
                template="{task_assignments}", public_url="unused",
            ), "")

    def preview(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")
        with patch("bot.app.group_reminder_occurrence", return_value=(
            date(2026, 11, 1), date(2026, 10, 31), None,
        )), patch("bot.app._load_service_task_assignments", new=AsyncMock(return_value=(
            {"звук": ["A"]}, True,
        ))):
            return asyncio.run(app.get_group_reminder_preview(
                reminder["id"], credentials, self.path, ZoneInfo("UTC"),
                self.registry, LOG, body="{informational_notes}\n{event_notes}",
            ))

    def test_preview_delivery_resolver_parity_and_explicit_db_error(self):
        self.plan()
        self.excel_notes()
        self.note()
        self.registry.publish_event_note(1001, "2026-11-01")
        preview = self.preview()
        self.assertTrue(preview["has_data"])
        actual = app._render_group_reminder(
            "{informational_notes}\n{event_notes}", {}, self.registry.get_service("sound"),
            {"звук": ["A"]}, {}, "01.11.2026",
            event_notes=resolve_event_note(
                self.registry, "sound", date(2026, 11, 1), public_url="unused",
            ),
        )
        self.assertEqual(preview["text"], actual)
        self.assertIn("2я часть членское", preview["text"])
        self.assertIn("<в зале>", plain_text(actual))
        with patch.object(self.registry, "resolve_event_note", side_effect=sqlite3.OperationalError("test")):
            broken = self.preview()
        self.assertFalse(broken["has_data"])
        self.assertIn("Не удалось прочитать заметки", broken["error"])

    def test_old_templates_do_not_read_notes(self):
        with patch.object(self.registry, "get_schedule_plan", side_effect=AssertionError("unexpected read")):
            self.assertEqual(resolve_event_note(
                self.registry, "sound", date(2026, 11, 1), template="{task_assignments}",
            ), "")

    def test_excel_notes_group_and_personal_delivery_match_previews(self):
        self.plan()
        self.excel_notes()
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.update_group_reminder(
            1001, reminder["id"], body="{event_notes}",
        )
        self.registry.set_service_personal_templates(
            1001, "sound", {"звук": "{name}\n{event_notes}"},
        )
        self.registry.set_user_notifications_enabled(501, "sound", True)
        text_id = self.registry.ensure_user_text(501, "sound", "звук")
        rule = self.registry.add_schedule(text_id, 1, "18:00")
        credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")
        bot = SimpleNamespace(send_message=AsyncMock())

        async def run():
            with patch("bot.app._load_service_task_assignments", new=AsyncMock(
                return_value=({"звук": ["A"]}, True),
            )), patch("bot.app.send_admin_reports", new=AsyncMock()):
                group_preview = await app.get_group_reminder_preview(
                    reminder["id"], credentials, self.path, ZoneInfo("UTC"),
                    self.registry, LOG,
                )
                await app._process_service_reminder(
                    bot, credentials, self.path, ZoneInfo("UTC"), self.registry,
                    "sound", reminder["id"], LOG, LOG,
                    run_date=date(2026, 11, 1) - timedelta(days=reminder["reminder_days"]),
                )
                await app._process_user_reminder_schedule(
                    bot, credentials, self.path, ZoneInfo("UTC"), self.registry,
                    rule["id"], LOG, LOG, run_date=date(2026, 10, 31),
                )
            with patch("bot.app._load_service_task_assignments", new=AsyncMock(
                return_value={"звук": ["A"]},
            )):
                personal_preview = await app._prepare_service_test_previews(
                    "sound", credentials, self.path, ZoneInfo("UTC"), self.registry, LOG,
                    group_template="{event_notes}",
                )
            return group_preview, personal_preview

        with patch("bot.app._next_sunday_in_tz", return_value=date(2026, 11, 1)), patch(
            "bot.app.group_reminder_occurrence",
            return_value=(date(2026, 11, 1), date(2026, 10, 31), None),
        ):
            group_preview, personal_preview = asyncio.run(run())
        group_messages = [call for call in bot.send_message.await_args_list if call.args[0] == -10002]
        personal_messages = [call for call in bot.send_message.await_args_list if call.args[0] == 501]
        self.assertEqual(len(group_messages), 1)
        self.assertEqual(len(personal_messages), 1)
        self.assertEqual(group_messages[0].args[1], render_screen_chunks(group_preview["text"])[0])
        self.assertIn("2я часть членское", group_messages[0].args[1])
        expected = "🔔 Звук · звук · 01.11.2026\n" + personal_preview["personal_messages"][0]["text"]
        self.assertEqual(personal_messages[0].args[1], render_screen_chunks(expected)[0])
        self.assertIn("2я часть членское", personal_messages[0].args[1])

    def test_group_delivery_matches_preview_and_note_change_does_not_resend(self):
        self.plan()
        self.note()
        self.registry.publish_event_note(1001, "2026-11-01")
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.update_group_reminder(
            1001, reminder["id"], body="{informational_notes}\n{event_notes}",
        )
        preview = self.preview()
        bot = SimpleNamespace(send_message=AsyncMock())
        credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")

        async def send():
            with patch("bot.app._load_service_task_assignments", new=AsyncMock(
                return_value=({"звук": ["A"]}, True),
            )), patch("bot.app.send_admin_reports", new=AsyncMock()):
                await app._process_service_reminder(
                    bot, credentials, self.path, ZoneInfo("UTC"), self.registry,
                    "sound", reminder["id"], LOG, LOG,
                    run_date=date(2026, 11, 1) - timedelta(days=reminder["reminder_days"]),
                )
        asyncio.run(send())
        group_messages = [call for call in bot.send_message.await_args_list if call.args[0] == -10002]
        self.assertEqual(len(group_messages), 1)
        expected = render_screen_chunks(preview["text"])[0]
        self.assertEqual(group_messages[0].args[1], expected)
        self.registry.save_event_note_draft(1001, "2026-11-01", "Изменено")
        self.registry.publish_event_note(1001, "2026-11-01")
        asyncio.run(send())
        self.assertEqual(len([
            call for call in bot.send_message.await_args_list if call.args[0] == -10002
        ]), 1)

    def test_group_reminder_ttl_deletes_its_message_not_monthly_graph(self):
        self.plan(chat_id=-10002, message_id=900)
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.set_group_reminder_default_ttl(1001, "sound", 1)
        bot = SimpleNamespace(
            send_message=AsyncMock(
                return_value=SimpleNamespace(message_id=500)
            ),
            delete_message=AsyncMock(),
        )
        credentials = SimpleNamespace(
            admin_tg_id=1001, yandex_public_url="unused"
        )

        async def send_and_expire():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["A"]}, True)),
            ), patch("bot.app.send_admin_reports", new=AsyncMock()):
                await app._process_service_reminder(
                    bot,
                    credentials,
                    self.path,
                    ZoneInfo("UTC"),
                    self.registry,
                    "sound",
                    reminder["id"],
                    LOG,
                    LOG,
                    run_date=date(2026, 10, 31),
                )
            now = datetime.now(timezone.utc) + timedelta(hours=1, seconds=1)
            await app._expire_group_reminder_messages(
                bot, self.registry, 1001, now, LOG
            )

        bot.delete_message.return_value = True
        asyncio.run(send_and_expire())
        bot.delete_message.assert_awaited_once_with(-10002, 500)
        self.assertEqual(
            self.registry.list_due_group_reminder_messages(
                datetime.now(timezone.utc) + timedelta(hours=1)
            ),
            [],
        )

    def test_expiry_record_failure_does_not_repeat_delivered_group_reminder(self):
        self.plan(chat_id=-10002, message_id=900)
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.set_group_reminder_default_ttl(1001, "sound", 1)
        bot = SimpleNamespace(
            send_message=AsyncMock(
                return_value=SimpleNamespace(message_id=500)
            ),
            delete_message=AsyncMock(return_value=True),
        )
        credentials = SimpleNamespace(
            admin_tg_id=1001, yandex_public_url="unused"
        )
        reports = AsyncMock()

        async def send():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["A"]}, True)),
            ), patch("bot.app.send_admin_reports", new=reports), patch.object(
                self.registry,
                "record_group_reminder_messages",
                side_effect=sqlite3.OperationalError("expiry write failed"),
            ):
                await app._process_service_reminder(
                    bot,
                    credentials,
                    self.path,
                    ZoneInfo("UTC"),
                    self.registry,
                    "sound",
                    reminder["id"],
                    LOG,
                    LOG,
                    run_date=date(2026, 10, 31),
                )
                await app._process_service_reminder(
                    bot,
                    credentials,
                    self.path,
                    ZoneInfo("UTC"),
                    self.registry,
                    "sound",
                    reminder["id"],
                    LOG,
                    LOG,
                    run_date=date(2026, 10, 31),
                )
            await app._expire_group_reminder_messages(
                bot,
                self.registry,
                1001,
                datetime.now(timezone.utc) + timedelta(hours=2),
                LOG,
            )

        asyncio.run(send())
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder["id"], "2026-11-01", "group:-10002"
        ))
        self.assertEqual(len([
            call for call in bot.send_message.await_args_list
            if call.args[0] == -10002
        ]), 1)
        bot.delete_message.assert_awaited_once_with(-10002, 500)
        self.assertEqual(
            self.registry.list_group_reminder_expiry_captures(), []
        )
        self.assertTrue(any(
            call.args[0] == 1001
            and "не удалось запланировать его удаление" in call.args[1]
            for call in bot.send_message.await_args_list
        ))
        self.assertGreaterEqual(reports.await_count, 1)

    def test_expiry_capture_survives_delivery_marker_failure(self):
        self.plan(chat_id=-10002, message_id=900)
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.set_group_reminder_default_ttl(1001, "sound", 1)
        bot = SimpleNamespace(
            send_message=AsyncMock(
                return_value=SimpleNamespace(message_id=500)
            ),
            delete_message=AsyncMock(return_value=True),
        )
        credentials = SimpleNamespace(
            admin_tg_id=1001, yandex_public_url="unused"
        )

        async def send_and_expire():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["A"]}, True)),
            ), patch("bot.app.send_admin_reports", new=AsyncMock()), patch.object(
                self.registry,
                "mark_group_reminder_delivered",
                side_effect=sqlite3.OperationalError("delivery write failed"),
            ):
                with self.assertRaisesRegex(
                    sqlite3.OperationalError, "delivery write failed"
                ):
                    await app._process_service_reminder(
                        bot,
                        credentials,
                        self.path,
                        ZoneInfo("UTC"),
                        self.registry,
                        "sound",
                        reminder["id"],
                        LOG,
                        LOG,
                        run_date=date(2026, 10, 31),
                    )
            self.assertEqual(
                len(self.registry.list_group_reminder_expiry_captures()), 1
            )
            await app._expire_group_reminder_messages(
                bot,
                self.registry,
                1001,
                datetime.now(timezone.utc) + timedelta(hours=2),
                LOG,
            )

        asyncio.run(send_and_expire())
        bot.delete_message.assert_awaited_once_with(-10002, 500)
        self.assertEqual(
            self.registry.list_group_reminder_expiry_captures(), []
        )

    def test_expiry_capture_survives_post_send_slot_check_failure(self):
        self.plan(chat_id=-10002, message_id=900)
        reminder = self.registry.list_group_reminders("sound")[0]
        self.registry.set_group_reminder_default_ttl(1001, "sound", 1)
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=500)),
            delete_message=AsyncMock(return_value=True),
        )
        credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")

        async def run():
            with patch(
                "bot.app._load_service_task_assignments",
                new=AsyncMock(return_value=({"звук": ["A"]}, True)),
            ), patch("bot.app.send_admin_reports", new=AsyncMock()), patch(
                "bot.app._same_reminder_slot",
                side_effect=[True, sqlite3.OperationalError("slot read failed")],
            ):
                with self.assertRaisesRegex(sqlite3.OperationalError, "slot read"):
                    await app._process_service_reminder(
                        bot, credentials, self.path, ZoneInfo("UTC"),
                        self.registry, "sound", reminder["id"], LOG, LOG,
                        run_date=date(2026, 10, 31),
                    )
            self.assertEqual(len(self.registry.list_group_reminder_expiry_captures()), 1)
            self.assertFalse(self.registry.is_group_reminder_delivered(
                reminder["id"], "2026-11-01", "group:-10002"
            ))
            await app._expire_group_reminder_messages(
                bot, self.registry, 1001,
                datetime.now(timezone.utc) + timedelta(hours=2), LOG,
            )

        asyncio.run(run())
        bot.delete_message.assert_awaited_once_with(-10002, 500)

    def test_terminal_deletion_warning_retries_without_redeleting(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        sent_at = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)
        self.registry.record_group_reminder_messages(
            "sound", reminder["id"], "2026-11-02", ((-10002, 504),), 1,
            sent_at=sent_at,
        )
        bot = SimpleNamespace(delete_message=AsyncMock(side_effect=(
            TelegramForbiddenError(
                DeleteMessage(chat_id=-10002, message_id=504), "Forbidden"
            )
        )))
        now = sent_at + timedelta(hours=1)

        async def run():
            with patch("bot.app._notify_admin", new=AsyncMock(
                side_effect=[False, True]
            )) as notify:
                await app._expire_group_reminder_messages(
                    bot, self.registry, 1001, now, LOG
                )
                self.assertEqual(len(
                    self.registry.list_group_reminder_expiry_warnings()
                ), 1)
                await app._expire_group_reminder_messages(
                    bot, self.registry, 1001, now + timedelta(minutes=1), LOG
                )
                self.assertEqual(notify.await_count, 2)
                self.assertEqual(
                    self.registry.list_group_reminder_expiry_warnings(), []
                )

        asyncio.run(run())
        bot.delete_message.assert_awaited_once_with(-10002, 504)

    def test_group_message_reference_ignores_non_group_destinations(self):
        message = SimpleNamespace(message_id=500)
        self.assertIsNone(group_message_reference(message, 1001))
        self.assertIsNone(group_message_reference(SimpleNamespace(), -10002))
        self.assertEqual(
            group_message_reference(message, -10002), (-10002, 500)
        )

    def test_group_reminder_expiry_retries_when_telegram_returns_false(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        sent_at = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)
        self.registry.record_group_reminder_messages(
            "sound",
            reminder["id"],
            "2026-11-02",
            ((-10002, 501),),
            1,
            sent_at=sent_at,
        )
        bot = SimpleNamespace(delete_message=AsyncMock(return_value=False))
        now = sent_at + timedelta(hours=1)
        error_at = now + timedelta(seconds=50)

        class ErrorTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return error_at

        with patch("bot.app.datetime", ErrorTime):
            asyncio.run(app._expire_group_reminder_messages(
                bot, self.registry, 1001, now, LOG
            ))

        retry = self.registry.list_due_group_reminder_messages(
            error_at + timedelta(seconds=1)
        )
        self.assertEqual(retry, [])
        retry = self.registry.list_due_group_reminder_messages(
            error_at + timedelta(seconds=2)
        )
        bot.delete_message.assert_awaited_once_with(-10002, 501)
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0]["message_id"], 501)

    def test_group_reminder_retry_after_starts_when_error_is_received(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        sent_at = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)
        self.registry.record_group_reminder_messages(
            "sound",
            reminder["id"],
            "2026-11-02",
            ((-10002, 502),),
            1,
            sent_at=sent_at,
        )
        tick_at = sent_at + timedelta(hours=1, seconds=1)
        error_at = tick_at + timedelta(seconds=50)

        class ErrorTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return error_at

        bot = SimpleNamespace(delete_message=AsyncMock(side_effect=TelegramRetryAfter(
            DeleteMessage(chat_id=-10002, message_id=502),
            "Flood control",
            60,
        )))
        with patch("bot.app.datetime", ErrorTime):
            asyncio.run(app._expire_group_reminder_messages(
                bot, self.registry, 1001, tick_at, LOG
            ))

        self.assertEqual(
            self.registry.list_due_group_reminder_messages(
                tick_at + timedelta(seconds=60)
            ),
            [],
        )
        retry = self.registry.list_due_group_reminder_messages(
            error_at + timedelta(seconds=60)
        )
        self.assertEqual([item["message_id"] for item in retry], [502])

    def test_group_reminder_forbidden_deletion_requires_manual_cleanup(self):
        reminder = self.registry.list_group_reminders("sound")[0]
        sent_at = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)
        self.registry.record_group_reminder_messages(
            "sound", reminder["id"], "2026-11-02", ((-10002, 503),), 1,
            sent_at=sent_at,
        )
        bot = SimpleNamespace(delete_message=AsyncMock(side_effect=(
            TelegramForbiddenError(
                DeleteMessage(chat_id=-10002, message_id=503), "Forbidden"
            )
        )), send_message=AsyncMock())
        now = sent_at + timedelta(hours=1)

        asyncio.run(app._expire_group_reminder_messages(
            bot, self.registry, 1001, now, LOG
        ))

        self.assertEqual(
            self.registry.list_due_group_reminder_messages(
                now + timedelta(days=1)
            ),
            [],
        )
        admin_text = bot.send_message.await_args.args[1]
        self.assertIn("удалите это сообщение вручную", admin_text.lower())
        self.assertIn("следующих автоудалений", admin_text.lower())

    def test_personal_preview_matches_real_delivery_and_db_failure_is_not_delivered(self):
        self.plan()
        self.note()
        self.registry.publish_event_note(1001, "2026-11-01")
        self.registry.set_service_personal_templates(
            1001, "sound", {"звук": "{name}\n{event_notes}"},
        )
        self.registry.set_user_notifications_enabled(501, "sound", True)
        text_id = self.registry.ensure_user_text(501, "sound", "звук")
        rule = self.registry.add_schedule(text_id, 1, "18:00")
        credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")
        bot = SimpleNamespace(send_message=AsyncMock())

        async def run():
            with patch("bot.app._load_service_task_assignments", new=AsyncMock(
                return_value=({"звук": ["A"]}, True),
            )):
                await app._process_user_reminder_schedule(
                    bot, credentials, self.path, ZoneInfo("UTC"), self.registry,
                    rule["id"], LOG, LOG, run_date=date(2026, 10, 31),
                )
        with patch.object(self.registry, "resolve_event_note", side_effect=sqlite3.OperationalError("test")):
            asyncio.run(run())
        self.assertFalse(self.registry.is_user_reminder_delivered(rule["id"], "2026-11-01"))
        self.assertFalse(any(call.args[0] == 501 for call in bot.send_message.await_args_list))
        with patch("bot.app._next_sunday_in_tz", return_value=date(2026, 11, 1)), patch(
            "bot.app._load_service_task_assignments", new=AsyncMock(return_value={"звук": ["A"]}),
        ):
            preview = asyncio.run(app._prepare_service_test_previews(
                "sound", credentials, self.path, ZoneInfo("UTC"), self.registry, LOG,
            ))
        asyncio.run(run())
        delivered = next(call.args[1] for call in bot.send_message.await_args_list if call.args[0] == 501)
        expected = "🔔 Звук · звук · 01.11.2026\n" + preview["personal_messages"][0]["text"]
        self.assertEqual(delivered, render_screen_chunks(expected)[0])
        self.assertTrue(self.registry.is_user_reminder_delivered(rule["id"], "2026-11-01"))


class EventNoteHandlerTest(unittest.TestCase):
    def setUp(self):
        EventNotesTest.setUp(self)
        self.context = SimpleNamespace(
            service_registry=self.registry, admin_id=1001, group_chat_id=-10001,
            timezone=ZoneInfo("UTC"), interaction_logger=LOG, debug_logger=LOG,
            bot=SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)),
                delete_message=AsyncMock(), edit_message_reply_markup=AsyncMock(),
            ),
        )
        dispatcher = SimpleNamespace(include_router=MagicMock())
        handlers.register(dispatcher, self.context)
        admin_router = dispatcher.include_router.call_args_list[0].args[0]
        self.callback = next(item.callback for item in admin_router.callback_query.handlers
                             if item.callback.__name__ == "on_event_notes")
        self.input = next(item.callback for item in admin_router.message.handlers
                          if item.callback.__name__ == "on_event_note_text")
        self.message = SimpleNamespace(
            from_user=SimpleNamespace(id=1001), chat=SimpleNamespace(id=1001, type="private"),
            message_id=1, answer=AsyncMock(return_value=SimpleNamespace(message_id=22)),
        )

    def click(self, data, actor=1001):
        cb = SimpleNamespace(
            data=data, from_user=SimpleNamespace(id=actor),
            message=self.message, answer=AsyncMock(),
        )
        asyncio.run(self.callback(cb))
        return cb

    def button(self, prefix):
        markup = self.message.answer.await_args.kwargs["reply_markup"]
        return next(button.callback_data for row in markup.inline_keyboard
                    for button in row if button.callback_data.startswith(prefix))

    def test_full_ui_text_publish_stale_and_unpublish(self):
        self.click("evn:home")
        self.click(self.button("evn:day:"))
        sunday = self.button("evn:text:")
        self.click(sunday)
        self.message.text = "Новая заметка"
        asyncio.run(self.input(self.message))
        publish = self.button("evn:publish:")
        self.click(publish)
        confirm = self.button("evn:publishok:")
        self.click(confirm)
        repeated = self.click(confirm)
        self.assertIn("устарел", repeated.answer.await_args.args[0])
        self.click(self.button("evn:unpublish:"))
        self.click(self.button("evn:unpublishok:"))
        self.assertFalse(self.registry.list_event_notes()[0]["published"])
        forbidden = self.click("evn:home", actor=501)
        self.assertIn("администраторам", forbidden.answer.await_args.args[0])

    def test_ui_configures_schedule_and_publishes_snapshot(self):
        now = datetime.now(ZoneInfo("UTC"))
        sunday = now.date() + timedelta(days=(6 - now.weekday()) % 7 + 7)
        self.click("evn:home")
        day_button = self.button("evn:day:")
        self.click(day_button.rsplit(":", 1)[0] + ":" + sunday.isoformat())
        self.click(self.button("evn:text:"))
        self.message.text = "Информация к собранию"
        asyncio.run(self.input(self.message))
        self.click(self.button("evn:schedule:"))
        send_at = (now + timedelta(days=1)).replace(second=0, microsecond=0, tzinfo=None)
        self.message.text = send_at.strftime("%d.%m.%Y %H:%M")
        asyncio.run(self.input(self.message))
        note = self.registry.get_event_note(sunday)
        self.assertEqual(note["draft_send_at"], send_at.isoformat(timespec="minutes"))
        self.assertIsNone(note["published_send_at"])
        self.click(self.button("evn:publish:"))
        self.click(self.button("evn:publishok:"))
        self.assertEqual(self.registry.get_event_note(sunday)["published_send_at"],
                         send_at.isoformat(timespec="minutes"))

    def test_ui_allows_updating_published_note_after_scheduled_time(self):
        now = datetime.now(ZoneInfo("UTC"))
        sunday = now.date() + timedelta(days=(6 - now.weekday()) % 7)
        self.registry.save_event_note_draft(1001, sunday, "Первый текст", ["sound"])
        send_at = (now - timedelta(minutes=5)).replace(tzinfo=None, second=0, microsecond=0)
        self.registry.set_event_note_send_at(1001, sunday, send_at.isoformat(timespec="minutes"))
        self.registry.publish_event_note(1001, sunday)
        self.click("evn:home")
        day_button = self.button("evn:day:")
        self.click(day_button.rsplit(":", 1)[0] + ":" + sunday.isoformat())
        self.click(self.button("evn:text:"))
        self.message.text = "Исправленный текст"
        asyncio.run(self.input(self.message))
        self.click(self.button("evn:publish:"))
        confirm = self.click(self.button("evn:publishok:"))
        self.assertFalse(confirm.answer.await_args.args)
        self.assertEqual(self.registry.get_event_note(sunday)["published_body"], "Исправленный текст")

    def test_concurrent_edit_cannot_publish_newer_unseen_text(self):
        self.click("evn:home")
        self.click(self.button("evn:day:"))
        self.click(self.button("evn:text:"))
        self.message.text = "Первый текст"
        asyncio.run(self.input(self.message))
        self.click(self.button("evn:publish:"))
        confirm = self.button("evn:publishok:")
        sunday = self.registry.list_event_notes()[0]["event_sunday"]
        self.registry.save_event_note_draft(1001, sunday, "Другой текст")
        response = self.click(confirm)
        self.assertIn("изменилась", response.answer.await_args.args[0])
        self.assertEqual(self.registry.resolve_event_note("sound", sunday), "")

    def test_target_selection_is_saved_to_draft_only(self):
        for service in self.registry.list_services():
            self.registry.set_service_enabled(1001, service["id"], True)
        self.click("evn:home")
        self.click(self.button("evn:day:"))
        self.click(self.button("evn:text:"))
        self.message.text = "Текст для служений"
        asyncio.run(self.input(self.message))
        self.click(self.button("evn:targets:"))
        self.click(self.button("evn:target:"))
        markup = self.message.answer.await_args.kwargs["reply_markup"]
        self.assertFalse(any(item.callback_data.startswith("ui_page:")
                             for row in markup.inline_keyboard for item in row))
        self.click(self.button("evn:page:"))
        self.click(self.button("evn:targetsok:"))
        note = self.registry.list_event_notes()[0]
        self.assertIsInstance(note["draft_targets"], list)
        self.assertFalse(note["published"])

    def test_disabled_saved_recipient_can_be_removed_but_not_selected_again(self):
        self.registry.set_service_enabled(1001, "kitchen", True)
        self.click("evn:home")
        self.click(self.button("evn:day:"))
        self.click(self.button("evn:text:"))
        self.message.text = "Текст для служений"
        asyncio.run(self.input(self.message))
        sunday = self.registry.list_event_notes()[0]["event_sunday"]
        self.registry.save_event_note_draft(
            1001, sunday, "Текст для служений", ["sound", "kitchen"],
        )
        self.registry.set_service_enabled(1001, "sound", False)
        self.click("evn:home")
        self.click(self.button("evn:day:"))
        self.click(self.button("evn:targets:"))
        markup = self.message.answer.await_args.kwargs["reply_markup"]
        remove = next(
            button for row in markup.inline_keyboard for button in row
            if button.callback_data.endswith(":sound")
        )
        self.assertIn("недоступно", remove.text)
        old_button = remove.callback_data
        self.click(old_button)
        markup = self.message.answer.await_args.kwargs["reply_markup"]
        self.assertFalse(any(
            button.callback_data.endswith(":sound")
            for row in markup.inline_keyboard for button in row
        ))
        forged = self.button("evn:target:").rsplit(":", 1)[0] + ":sound"
        rejected = self.click(forged)
        self.assertIn("недоступно", rejected.answer.await_args.args[0])
        self.click(self.button("evn:targetsok:"))
        self.assertEqual(self.registry.get_event_note(sunday)["draft_targets"], ["kitchen"])
        self.click(self.button("evn:text:"))
        self.message.text = "Исправленный текст"
        asyncio.run(self.input(self.message))
        self.assertEqual(self.registry.get_event_note(sunday)["draft_body"], "Исправленный текст")

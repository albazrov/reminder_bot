"""Решение 17, шаг 5а: напоминание служения считается от воскресенья,
напоминание задачи — от дня своей задачи (спевка — вс −4, среда)."""
import asyncio
import hashlib
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

from bot.scheduler import (
    group_reminder_occurrence,
    group_reminder_period_offsets,
    group_reminder_period_status,
    in_reminder_period,
    is_reminder_event_date,
    next_reminder_occurrence,
    reminder_occurrence,
    reminder_period_status,
)
from bot.service_registry import ServiceRegistry

TZ = ZoneInfo("UTC")
SUPER = 1001
WEDNESDAY = date(2026, 10, 28)
SUNDAY = date(2026, 11, 1)


class TaskDayRulesTest(unittest.TestCase):
    def test_event_date_matches_reminder_day(self):
        common = {"task": None}
        sound = {"task": "звук", "task_day": None}
        rehearsal = {"task": "спевка", "task_day": -4}
        self.assertTrue(is_reminder_event_date(SUNDAY, common))
        self.assertFalse(is_reminder_event_date(WEDNESDAY, common))
        self.assertTrue(is_reminder_event_date(SUNDAY, sound))
        self.assertFalse(is_reminder_event_date(WEDNESDAY, sound))
        self.assertTrue(is_reminder_event_date(WEDNESDAY, rehearsal))
        self.assertFalse(is_reminder_event_date(SUNDAY, rehearsal))
        # День задачи без задачи не действует.
        self.assertFalse(
            is_reminder_event_date(WEDNESDAY, {"task": None, "task_day": -4})
        )

    def test_occurrence_from_task_day(self):
        monday = datetime(2026, 10, 26, 12, 0, tzinfo=TZ)
        self.assertEqual(
            next_reminder_occurrence(monday, 1, "18:00", day_offset=-4),
            (WEDNESDAY, date(2026, 10, 27)),
        )
        # Отправка на эту среду прошла — следующая среда.
        late = datetime(2026, 10, 27, 19, 0, tzinfo=TZ)
        self.assertEqual(
            next_reminder_occurrence(late, 1, "18:00", day_offset=-4),
            (date(2026, 11, 4), date(2026, 11, 3)),
        )
        # После воскресенья: «вс +1» — понедельник этой же недели.
        self.assertEqual(
            next_reminder_occurrence(
                datetime(2026, 11, 2, 9, 0, tzinfo=TZ), 0, "18:00",
                day_offset=1,
            ),
            (date(2026, 11, 2), date(2026, 11, 2)),
        )
        self.assertEqual(
            reminder_occurrence(monday, {
                "reminder_days": 0, "reminder_time": "18:00",
                "task": "спевка", "task_day": -4,
            }),
            (WEDNESDAY, WEDNESDAY),
        )

    def test_period_counts_week_sunday(self):
        # Период «с 01.11»: среда 28.10 — уже неделя 01.11.
        reminder = {
            "task": "спевка", "task_day": -4,
            "active_from": "2026-11-01", "active_until": "2026-11-08",
        }
        self.assertTrue(in_reminder_period(WEDNESDAY, reminder))
        self.assertTrue(in_reminder_period(date(2026, 11, 4), reminder))
        self.assertFalse(in_reminder_period(date(2026, 11, 11), reminder))
        monday = datetime(2026, 10, 26, 12, 0, tzinfo=TZ)
        self.assertEqual(
            reminder_occurrence(monday, {
                **reminder, "reminder_days": 1, "reminder_time": "18:00",
            }),
            (WEDNESDAY, date(2026, 10, 27)),
        )
        self.assertIsNone(reminder_occurrence(
            datetime(2026, 11, 5, 12, 0, tzinfo=TZ),
            {**reminder, "reminder_days": 1, "reminder_time": "18:00"},
        ))
        # Статус: среда 28.10 — уже активно, четверг 05.11 — завершено.
        self.assertEqual(reminder_period_status(reminder, WEDNESDAY), "active")
        self.assertEqual(
            reminder_period_status(reminder, date(2026, 10, 27)), "pending"
        )
        self.assertEqual(
            reminder_period_status(reminder, date(2026, 11, 5)), "ended"
        )
        # «вс +1»: понедельник после последнего воскресенья — ещё активно.
        monday_task = {**reminder, "task_day": 1}
        self.assertEqual(
            reminder_period_status(monday_task, date(2026, 11, 9)), "active"
        )


class TaskDayProcessingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.registry = ServiceRegistry(self.tmp / "registry.sqlite3")
        self.registry.initialize(SUPER, -10001)
        self.registry.set_service_task_enabled(SUPER, "sound", "спевка", True)
        self.registry.set_service_task_day(SUPER, "sound", "спевка", -4)
        self.registry.set_group_chat(SUPER, "sound", -20002, enabled=True)
        for task in self.registry.list_service_tasks("sound"):
            self.registry.set_service_task_schedule_label(SUPER, "sound", task["name"], True)

    def tearDown(self):
        self._tmp.cleanup()

    def reminder(self, task: str | None, days: int = 0) -> int:
        reminder_id = self.registry.add_group_reminder(
            SUPER, "sound", days, "10:00", f"Текст {task}\n{{task_assignments}}",
            allow_duplicate=True,
        )
        if task:
            self.registry.set_group_reminder_task(SUPER, reminder_id, task)
        return reminder_id

    def process(self, reminder_id: int, run_date: date | None, assignments: dict, *, today=WEDNESDAY, sends=None, service_id="sound"):
        from bot import app

        bot = SimpleNamespace(send_message=AsyncMock())
        if sends is not None:
            async def telegram(chat_id, *args, **kwargs):
                sends.append(("telegram", chat_id))
                return SimpleNamespace(message_id=7)
            bot.send_message.side_effect = telegram
        logger = MagicMock()

        async def scheduled(service_id, rule_id, scheduled_date, *, max_retry=None):
            await app._process_service_reminder(
                bot, SimpleNamespace(admin_tg_id=SUPER, yandex_public_url=""), self.tmp, TZ,
                self.registry, service_id, rule_id, logger, logger,
                run_date=scheduled_date,
                state_cache=SimpleNamespace(state={}, save=MagicMock()),
                _max_retry=max_retry,
                _ordinary_only=bool(max_retry and max_retry["ordinary_only"]),
            )

        async def run():
            with patch.object(
                app, "_load_service_task_assignments",
                new=AsyncMock(return_value=(assignments, True)),
            ) as load, patch.object(
                app, "_has_approved_schedule_for_event", return_value=True,
            ), patch.object(
                app, "_notify_admin", new=AsyncMock(return_value=True)
            ) as notify, patch.object(
                app, "send_admin_reports", new=AsyncMock()
            ), patch.object(app, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(today.year, today.month, today.day, tzinfo=TZ)
                if run_date is None:
                    await app._retry_max_group_reminders(self.registry, scheduled)
                else:
                    await scheduled(service_id, reminder_id, run_date)
            return load, notify

        load, notify = asyncio.run(run())
        return bot, load, notify

    def test_unlinked_assignment_is_a_plain_name_in_both_group_chats(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        self.registry.update_group_reminder(
            SUPER, reminder_id, body="{task_responsibles}\n{task_assignments}",
        )
        bot, _, _ = self.process(reminder_id, WEDNESDAY, {"спевка": ["Мария"]})
        telegram = bot.send_message.call_args.args[1]
        max_text = session.request.call_args.kwargs["json"]["text"]
        for text in (telegram, max_text):
            self.assertIn("Мария", text)
            self.assertNotIn("не привязан", text)

    def test_grouped_text_and_visibility_are_equal_in_telegram_and_max(self):
        import html
        import re
        from tests.test_max_api import mock_max
        for visible in (True, False):
            with self.subTest(visible=visible):
                client, session, _ = mock_max()
                self.registry.max_client = client
                if not self.registry.get_service("sound").get("max_chat_id"):
                    self.registry.redeem_max_link_code(
                        self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда")
                self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", visible)
                reminder = self.reminder(None)
                self.registry.update_group_reminder(SUPER, reminder,
                                                   body="Дата {sunday_date}\n\n{task_assignments}")
                telegram, _, _ = self.process(reminder, SUNDAY, {"звук": ["A", "B"]}, today=SUNDAY)
                tg_text = html.unescape(re.sub(r"<[^>]+>", "", telegram.send_message.call_args.args[1]))
                max_text = session.request.call_args.kwargs["json"]["text"]
                self.assertEqual(max_text, tg_text)
                self.assertEqual(max_text.count("звук"), int(visible))
                self.assertEqual(max_text.count("01.11.2026"), 1)
                self.assertIn("• A\n• B", max_text)
                self.registry.update_group_reminder(SUPER, reminder, enabled=False)

    def test_max_does_not_inject_hidden_assignments_into_custom_text(self):
        from tests.test_max_api import mock_max
        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда")
        self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", False)
        reminder = self.reminder(None)
        body = "Своя строка: звук. Не менять этот текст."
        self.registry.update_group_reminder(SUPER, reminder, body=body)
        telegram, _, _ = self.process(reminder, SUNDAY, {"звук": ["A"]}, today=SUNDAY)
        self.assertEqual(session.request.call_args.kwargs["json"]["text"], body)
        self.assertEqual(telegram.send_message.call_args.args[1], "<b>" + body + "</b>")

    def test_visibility_change_during_partial_max_delivery_refreshes_pending_text(self):
        from tests.test_max_api import mock_max
        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда")
        reminder = self.reminder(None)
        self.registry.update_group_reminder(SUPER, reminder, body="{task_assignments}\n{event_notes}")
        async def change_visibility():
            self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", False)
            return {"message": {"body": {"mid": "m"}}}
        response.json.side_effect = change_visibility
        names = [f"Participant {index:02} " + "A" * 230 for index in range(20)]
        with patch("bot.app.resolve_event_note", return_value="A note"):
            self.process(reminder, SUNDAY, {"звук": names}, today=SUNDAY)
        session.request.assert_called_once()
        self.assertTrue(self.registry.pending_max_group_reminders())
        with patch("bot.app.resolve_event_note", return_value="A note"):
            self.process(reminder, None, {"звук": names}, today=SUNDAY)
        fresh = "\n".join(c.kwargs["json"]["text"] for c in session.request.call_args_list[1:])
        self.assertIn("Актуальный текст", fresh)
        self.assertNotIn("звук", fresh)
        self.assertIn("Participant 19", fresh)
        self.assertFalse(self.registry.pending_max_group_reminders())

    def test_grouped_correction_detects_people_swapping_tasks_and_resumes_cursor(self):
        from bot.presentation import format_task_assignments
        reminder = self.reminder(None)
        key = reminder, SUNDAY.isoformat(), -9001
        def prepare(assignments):
            return self.registry.prepare_max_group_reminder(
                *key, [format_task_assignments(assignments), "Окончание"],
                run_date=SUNDAY, ordinary_only=False, grouped_text=True)
        old = {"звук": ["A"], "сборка": ["B"]}
        new = {"звук": ["B"], "сборка": ["A"]}
        parts, _, generation = prepare(old)
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        changed, cursor, generation = prepare(new)
        self.assertEqual(cursor, 1)
        self.assertEqual(changed[0], parts[0])
        self.assertIn("Актуальный текст", changed[cursor])
        self.assertIn("звук\n• B", changed[cursor])
        self.assertIn("сборка\n• A", changed[cursor])
        self.assertEqual(prepare(new), (changed, cursor, generation))

    def test_cancellation_after_partial_grouped_correction_does_not_repeat_snapshot_lines(self):
        reminder = self.reminder(None)
        key = reminder, SUNDAY.isoformat(), -9001
        def prepare(parts, cancellation=False):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=SUNDAY, ordinary_only=False,
                grouped_text=True, cancellation=cancellation)
        _, _, generation = prepare(["Team\n• A", "Pending"])
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        corrected, cursor, generation = prepare(["Team\n• B", "x" * 5000])
        self.assertGreater(len(corrected), cursor + 1)
        self.registry.advance_max_group_reminder(*key, cursor, generation=generation, complete=False)
        cancelled, cursor, generation = prepare([], True)
        self.assertEqual(len(cancelled[cursor:]), 1)
        self.assertIn("отменены", cancelled[cursor])
        self.assertNotIn("Актуальный текст", cancelled[cursor])
        self.assertNotIn("Team", cancelled[cursor])
        self.registry.advance_max_group_reminder(*key, cursor, generation=generation, complete=True, cancellation=True)
        self.assertFalse(self.registry.is_group_reminder_delivered(*key[:2], "max:-9001"))

    def test_transient_ack_failure_retries_database_without_reposting(self):
        import sqlite3
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        advance = self.registry.advance_max_group_reminder
        attempts = []
        def acknowledge(*args, **kwargs):
            attempts.append((args, kwargs))
            if len(attempts) == 1:
                raise sqlite3.OperationalError("locked")
            return advance(*args, **kwargs)

        with patch.object(self.registry, "advance_max_group_reminder", side_effect=acknowledge):
            self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        session.request.assert_called_once()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "max:-9001",
        ))

    def test_max_range_reminder_uses_service_dates_with_custom_template(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.approve_sound_range(-2)
        reminder_id = self.reminder("звук")
        self.registry.update_group_reminder(
            SUPER, reminder_id, body="{sunday_date} · {task_responsibles}",
        )

        self.process(reminder_id, WEDNESDAY, {"звук": ["Алексей"]})

        session.request.assert_called_once()
        text = session.request.call_args.kwargs["json"]["text"]
        self.assertIn("28.10.2026 – 30.10.2026", text)
        self.assertIn("Алексей", text)
        self.assertNotIn("01.11.2026", text)

    def test_range_task_responsibles_uses_one_off_contact_in_preview_and_delivery(self):
        from bot import app, schedule_editor

        self.approve_sound_range(-2)
        self.registry.bind_service_member(SUPER, "sound", "Анна", 5005, tasks=[])
        with self.registry._connection() as db:
            self.registry._write_contact(db, SUPER, "sound", "звук", "Анна", 5007, "")

        def editor(action, **payload):
            return schedule_editor.execute(self.registry, SUPER, "sound", "2026-11", {"action": action, **payload})

        draft = editor("create", version=editor("load")["version"])
        operation = {"op": "replace", "day": SUNDAY.isoformat(), "task": "звук",
                     "person": "Алексей", "new_person": "Анна · 5005"}
        preview = editor("preview", version=draft["version"], operations=[operation])
        editor("approve", version=draft["version"], operations=[operation], acknowledged_warnings=preview["warnings"])
        reminder = self.reminder("звук")
        self.registry.update_group_reminder(SUPER, reminder, body="{task_responsibles}\n{task_assignments}")
        result = asyncio.run(app.get_group_reminder_preview(
            reminder, SimpleNamespace(admin_tg_id=SUPER, yandex_public_url=""), self.tmp, TZ,
            self.registry, MagicMock(), saved_occurrence=(SUNDAY, WEDNESDAY, SUNDAY),
        ))
        self.assertEqual(result["text"].count("LINK:5005:"), 2)
        self.assertNotIn("LINK:5007:", result["text"])
        bot, _, _ = self.process(reminder, WEDNESDAY, {})
        sent = bot.send_message.call_args.args[1]
        self.assertEqual(sent.count("tg://user?id=5005"), 2)
        self.assertNotIn("tg://user?id=5007", sent)

    def approve_sound_range(self, end):
        self.registry.set_service_task_enabled(SUPER, "sound", "спевка", False)
        self.registry.set_service_task_enabled(SUPER, "sound", "сборка", False)
        self.registry.set_responsible_contact(SUPER, "sound", "звук", "Алексей", 501)
        sunday = SUNDAY.isoformat()
        slots = {sunday: {"звук": ["Алексей"]}}

        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-4, end], "default_day": -4}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"Алексей": -4}}},
        )

    def test_office_max_deadline_includes_sunday_send_and_retry(self):
        from tests.test_max_api import mock_max
        service = "office_cleaning"
        task = "Уборка в офисе"
        sunday = date(2026, 12, 20)
        self.registry.set_group_chat(SUPER, service, -20003, enabled=True)
        self.registry.set_service_task_day(SUPER, service, task, -3)
        slots = {sunday.isoformat(): {task: ["Участник"]}}
        self.registry.save_schedule_draft(
            service, "2026-12", run_id=None, dates=list(slots),
            tasks=[{"name": task, "needed": 1, "max": 1, "day": -3}],
            slots=slots, last_served={},
        )
        offsets = {sunday.isoformat(): {task: {"Участник": -3}}}
        self.registry.approve_schedule_plan(
            SUPER, service, "2026-12", slots, chat_id=None, message_id=None,
            approved_slot_days=offsets, approved_fixed_days=offsets,
        )
        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, service), -9003, "Команда",
        )
        reminder_id = self.registry.add_group_reminder(
            SUPER, service, 0, "10:00", "{task_assignments}", task=task,
        )
        response.status = 503
        telegram, _, _ = self.process(
            reminder_id, sunday, {task: ["Участник"]}, today=sunday, service_id=service,
        )
        telegram.send_message.assert_awaited_once()
        session.request.assert_called_once()
        self.assertEqual(self.registry.pending_max_group_reminders()[0]["last_day"], sunday.isoformat())
        response.status = 200
        session.request.reset_mock()
        telegram, _, _ = self.process(
            reminder_id, None, {}, today=sunday, service_id=service,
        )
        telegram.send_message.assert_not_awaited()
        session.request.assert_called_once()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])
        # A retry cannot use the send-date extension on the following day.
        reminder_id = self.registry.add_group_reminder(
            SUPER, service, 0, "11:00", "{task_assignments}", task=task,
        )
        response.status = 503
        self.process(reminder_id, sunday, {task: ["Участник"]}, today=sunday, service_id=service)
        session.request.reset_mock()
        self.process(reminder_id, None, {}, today=sunday + timedelta(days=1), service_id=service)
        session.request.assert_not_called()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])

    def test_office_period_starts_on_sunday_for_fixed_day_ranges(self):
        service = "office_cleaning"
        task = "Уборка в офисе"
        sunday = date(2026, 12, 20)
        for offset in (-3, 3):
            with self.subTest(offset=offset):
                self.registry.set_service_task_day(SUPER, service, task, offset)
                slots = {sunday.isoformat(): {task: ["Участник"]}}
                self.registry.save_schedule_draft(
                    service, "2026-12", run_id=None, dates=list(slots),
                    tasks=[{"name": task, "needed": 1, "max": 1, "day": offset}],
                    slots=slots, last_served={},
                )
                offsets = {sunday.isoformat(): {task: {"Участник": offset}}}
                self.registry.approve_schedule_plan(
                    SUPER, service, "2026-12", slots, chat_id=None, message_id=None,
                    approved_slot_days=offsets, approved_fixed_days=offsets,
                )
                reminder = {
                    "service_id": service, "task": task, "task_day": offset,
                    "reminder_days": 0, "reminder_time": "10:00",
                    "active_from": sunday.isoformat(), "active_until": sunday.isoformat(),
                }
                self.assertEqual(group_reminder_period_offsets(self.registry, reminder), (0, max(0, offset)))
                self.assertEqual(group_reminder_period_status(self.registry, reminder, sunday), "active")
                self.assertEqual(group_reminder_period_status(self.registry, reminder, sunday - timedelta(days=1)), "pending")
                self.assertEqual(
                    group_reminder_occurrence(datetime(2026, 12, 20, 9, tzinfo=TZ), reminder, self.registry, service),
                    (sunday, sunday, sunday),
                )

    def test_initial_max_post_checks_deadline_after_rate_limit_wait(self):
        from bot import app
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        send = client.send_message

        async def after_midnight(*args, **kwargs):
            app.datetime.now.return_value += timedelta(days=1)
            return await send(*args, **kwargs)

        with patch.object(client, "send_message", side_effect=after_midnight):
            telegram, _, _ = self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        telegram.send_message.assert_awaited_once()
        session.request.assert_not_called()

    def test_week_field_covers_max_range_assignment_only_once(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.approve_sound_range(-2)
        reminder_id = self.reminder("звук")
        self.registry.update_group_reminder(SUPER, reminder_id, body="{week_task_assignments}")
        self.process(reminder_id, WEDNESDAY, {"звук": ["Алексей"]})
        self.assertEqual(session.request.call_args.kwargs["json"]["text"].count("Алексей"), 1)

    def test_changed_excel_notes_defer_max_until_fresh_render(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        self.registry.update_group_reminder(SUPER, reminder_id, body="{informational_notes} {task_assignments}")
        assignments = {"спевка": ["Елисей"], "вход": {"names": ["со двора"], "is_informational": True}}
        # Загрузка в фикстуре возвращает пустой снимок, затем в Excel появилась заметка.
        with patch("bot.app._range_informational_notes", return_value="📌 новая заметка"):
            telegram, _, _ = self.process(reminder_id, WEDNESDAY, assignments)
        telegram.send_message.assert_awaited_once()
        session.request.assert_not_called()
        retry, _, _ = self.process(reminder_id, None, {"спевка": ["Елисей"]})
        retry.send_message.assert_not_awaited()
        session.request.assert_called_once()
        self.assertNotIn("со двора", session.request.call_args.kwargs["json"]["text"])

    def test_max_range_retry_can_send_after_approval_extends_deadline(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.approve_sound_range(0)
        reminder_id = self.reminder("звук")
        response.status = 503
        self.process(reminder_id, WEDNESDAY, {"звук": ["Алексей"]})
        self.assertEqual(self.registry.pending_max_group_reminders()[0]["last_day"], SUNDAY.isoformat())
        self.approve_sound_range(2)
        response.status = 200
        session.request.reset_mock()
        bot, _, _ = self.process(reminder_id, None, {}, today=date(2026, 11, 2))

        session.request.assert_called_once()
        self.assertIn("03.11", session.request.call_args.kwargs["json"]["text"])
        bot.send_message.assert_not_awaited()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])

    def test_max_records_part_accepted_while_time_of_ongoing_range_is_edited(self):
        from tests.test_max_api import mock_max

        class RegistryDate(date):
            @classmethod
            def today(cls):
                return date(2026, 11, 3)

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.approve_sound_range(2)
        reminder_id = self.reminder("звук")
        parts = ["Первая часть", "Следующая часть"]
        response.status = 503
        with patch("bot.max_api.reminder_message_parts", return_value=parts):
            self.process(reminder_id, WEDNESDAY, {})
            response.status = 200
            session.request.reset_mock()

            async def accepted_while_editing():
                with patch("bot.service_registry.date", RegistryDate):
                    self.registry.update_group_reminder(SUPER, reminder_id, time="11:00")
                return {"message": {"body": {"mid": "m"}}}

            response.json.side_effect = accepted_while_editing
            self.process(reminder_id, None, {}, today=date(2026, 11, 3))
            self.assertEqual(
                [call.kwargs["json"]["text"] for call in session.request.call_args_list], [parts[0]],
            )
            response.json.side_effect = None
            self.process(reminder_id, None, {}, today=date(2026, 11, 3))

        self.assertEqual(
            [call.kwargs["json"]["text"] for call in session.request.call_args_list], parts,
        )
        self.assertTrue(self.registry.is_group_reminder_delivered(reminder_id, SUNDAY.isoformat(), "max:-9001"))

    def test_group_reminder_max_retries_without_resending_telegram(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        code = self.registry.issue_max_link_code(SUPER, "sound")
        self.registry.redeem_max_link_code(code, -9001, "Команда")
        reminder_id = self.reminder("спевка")
        self.registry.update_group_reminder(
            SUPER, reminder_id, body="{sunday_date}\n{task_assignments}",
        )
        response.status = 503
        bot, _, notify = self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        bot.send_message.assert_awaited_once()
        self.assertIn("не доставлено в MAX", notify.await_args.args[2])

        response.status = 200
        bot, loader, _ = self.process(reminder_id, None, {"спевка": ["Елисей"]})
        self.assertEqual(loader.await_args.kwargs["only_date"], WEDNESDAY)
        bot.send_message.assert_not_awaited()
        self.assertEqual(session.request.call_count, 2)
        text = session.request.call_args.kwargs["json"]["text"]
        self.assertIn("28.10.2026", text)
        self.assertIn("Елисей", text)

        with self.registry._connection() as connection:
            connection.execute("UPDATE services SET group_chat_id=NULL WHERE id='sound'")
        self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        self.assertEqual(session.request.call_count, 2)
        session.request.reset_mock()
        bot, _, notify = self.process(reminder_id, date(2026, 11, 4), {"спевка": ["Елисей"]})
        bot.send_message.assert_not_awaited()
        notify.assert_not_awaited()
        session.request.assert_called_once()

    def test_max_retry_discards_a_past_service(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        response.status = 503
        self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        self.assertTrue(self.registry.pending_max_group_reminders())

        session.request.reset_mock()
        response.status = 200
        self.process(reminder_id, None, {"спевка": ["Елисей"]}, today=SUNDAY)

        session.request.assert_not_called()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])

    def test_revoked_note_does_not_leave_with_next_max_part(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        self.registry.update_group_reminder(SUPER, reminder_id, body="{task_assignments}\n{event_notes}")
        note = "Заметка к служению"
        async def revoke():
            nonlocal note
            note = ""
            return {"message": {"body": {"mid": "m"}}}

        response.json.side_effect = revoke
        names = [f"Участник {index:02} " + "А" * 230 for index in range(20)]
        with patch("bot.app.resolve_event_note", side_effect=lambda *a, **kw: note):
            self.process(reminder_id, WEDNESDAY, {"спевка": names})
            session.request.assert_called_once()
            self.assertTrue(self.registry.pending_max_group_reminders())
            self.process(reminder_id, None, {"спевка": names})
        self.assertGreater(session.request.call_count, 1)
        texts = [call.kwargs["json"]["text"] for call in session.request.call_args_list]
        self.assertTrue(all("Заметка к служению" not in text for text in texts))
        self.assertEqual(sum("Участник 00" in text for text in texts), 2)
        self.assertIn("Актуальный текст", texts[1])
        self.assertFalse(self.registry.pending_max_group_reminders())

    def test_telegram_delivery_write_failure_leaves_max_recoverable(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        with patch.object(self.registry, "mark_group_reminder_delivered",
                          side_effect=sqlite3.OperationalError("busy")), self.assertRaises(sqlite3.OperationalError):
            self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        session.request.assert_not_called()
        self.assertEqual(len(self.registry.pending_max_group_reminders()), 1)
        retry_bot, _, _ = self.process(reminder_id, None, {"спевка": ["Елисей"]})
        retry_bot.send_message.assert_not_awaited()
        session.request.assert_called_once()
        self.assertFalse(self.registry.pending_max_group_reminders())

    def test_temporary_replacement_read_failure_preserves_max_retry(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        with patch.object(self.registry, "list_replacements", side_effect=sqlite3.OperationalError("busy")):
            bot, _, _ = self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        bot.send_message.assert_awaited_once()
        session.request.assert_not_called()
        self.assertEqual(len(self.registry.pending_max_group_reminders()), 1)
        retry_bot, _, _ = self.process(reminder_id, None, {"спевка": ["Елисей"]})
        retry_bot.send_message.assert_not_awaited()
        session.request.assert_called_once()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])

    def test_group_reminder_max_retry_refreshes_parts_after_assignment_changes(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.registry.set_group_chat(SUPER, "sound", None, enabled=True)
        reminder_id = self.reminder("спевка")
        self.registry.update_group_reminder(
            SUPER, reminder_id, body="{sunday_date}\n{task_assignments}",
        )
        request = session.request.return_value
        sent_parts = []

        def respond(method, url, *, json, **kwargs):
            sent_parts.append(json["text"])
            response.status = 503 if len(sent_parts) == 2 else 200
            return request

        session.request.side_effect = respond
        old_names = [f"Прежний участник {index:02} " + "А" * 230 for index in range(20)]
        self.process(reminder_id, WEDNESDAY, {"спевка": old_names})
        self.assertEqual(len(sent_parts), 2)
        self.assertIn("Прежний участник 19", sent_parts[1])
        self.assertFalse(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "max:-9001",
        ))

        new_names = ["Новый участник", *old_names[:-1]]
        self.process(reminder_id, None, {"спевка": new_names})
        self.assertEqual(len(sent_parts), 4)
        self.assertIn("Новый участник", sent_parts[2])
        self.assertNotIn("Прежний участник 19", sent_parts[2])
        self.assertIn("Прежний участник 00", sent_parts[2])
        self.assertIn("Актуальный текст", sent_parts[2])
        self.assertNotIn("Прежний участник 19", "\n".join(sent_parts[2:]))
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "max:-9001",
        ))

    def test_max_retry_with_removed_task_cancels_only_confirmed_parts(self):
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        key = reminder_id, WEDNESDAY.isoformat(), -9001
        _, _, generation = self.registry.prepare_max_group_reminder(
            *key, ["спевка — Анна", "спевка — Борис"], run_date=WEDNESDAY, ordinary_only=False,
        )
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        bot, _, _ = self.process(reminder_id, None, {"звук": ["Иван"]})
        session.request.assert_called_once()
        self.assertIn("Больше не актуально:\nспевка — Анна", session.request.call_args.kwargs["json"]["text"])
        self.assertFalse(self.registry.is_group_reminder_delivered(*key[:2], "max:-9001"))
        bot.send_message.assert_not_called()

    def test_legacy_max_queue_keeps_link(self):
        from tests.test_max_api import mock_max
        from tests.test_reminder_links import link
        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        key = reminder_id, WEDNESDAY.isoformat(), -9001
        self.registry.prepare_max_group_reminder(*key, ["old"], run_date=WEDNESDAY, ordinary_only=False)
        with self.registry._connection() as db:
            db.execute("UPDATE max_group_reminder_parts SET contextual=0, layout_version=0")
        self.registry.update_group_reminder(SUPER, reminder_id, body=link("https://example.org/plan"))
        self.assertEqual(self.registry.max_group_reminder_layout(*key), 0)
        self.process(reminder_id, None, {"спевка": ["Анна"]})
        self.assertIn("https://example.org/plan", session.request.call_args.kwargs["json"]["text"])

    def test_legacy_max_retry_finishes_with_original_parts(self):
        from tests.test_max_api import mock_max
        from bot.max_api import message_parts
        from bot.app import _render_group_reminder

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        template = "{sunday_date}\n{task_assignments}"
        self.registry.update_group_reminder(SUPER, reminder_id, body=template)
        assignments = {"спевка": [f"Участник {index} " + "А" * 230 for index in range(20)]}
        text = _render_group_reminder(
            template, self.registry.get_group_reminder(reminder_id), self.registry.get_service("sound"),
            assignments, {}, "28.10.2026",
        )
        parts = message_parts(text)
        self.assertEqual(len(parts), 2)
        key = reminder_id, WEDNESDAY.isoformat(), -9001
        self.registry.prepare_max_group_reminder(*key, parts, run_date=WEDNESDAY, ordinary_only=False)
        with self.registry._connection() as connection:
            connection.execute("UPDATE max_group_reminder_parts SET contextual=0, next_part=1, last_day=NULL")
        self.process(reminder_id, None, assignments)
        session.request.assert_called_once()
        self.assertEqual(session.request.call_args.kwargs["json"]["text"], parts[1])

    def test_pre_upgrade_contextual_queue_keeps_its_layout_and_cursor(self):
        from bot.max_api import reminder_message_parts
        from bot.presentation import format_task_assignments
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder = self.reminder("спевка")
        self.registry.update_group_reminder(SUPER, reminder, body="{sunday_date}\n{task_assignments}")
        assignments = {"спевка": [f"Participant {index:02} " + "A" * 230 for index in range(20)]}
        text = "28.10.2026\n" + format_task_assignments(assignments, assignment_date="28.10.2026")
        parts = reminder_message_parts(text)
        self.assertEqual(len(parts), 2)
        key = reminder, WEDNESDAY.isoformat(), -9001
        _, _, generation = self.registry.prepare_max_group_reminder(
            *key, parts, run_date=WEDNESDAY, ordinary_only=False,
        )
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        with self.registry._connection() as connection:
            connection.execute("ALTER TABLE max_group_reminder_parts DROP COLUMN layout_version")
        self.registry.initialize(SUPER, -10001)
        self.assertEqual(self.registry.max_group_reminder_layout(*key), 1)
        self.process(reminder, None, assignments)
        session.request.assert_called_once()
        self.assertEqual(session.request.call_args.kwargs["json"]["text"], parts[1])

    def test_legacy_retry_preserves_original_headings_even_when_hidden(self):
        from bot.app import _render_group_reminder
        from bot.max_api import message_parts, reminder_message_parts
        from bot.presentation import format_task_assignments
        from tests.test_max_api import mock_max

        for contextual, hidden_before, append in ((0, True, False), (0, True, True), (0, False, False), (1, False, False)):
            with self.subTest(contextual=contextual, hidden_before=hidden_before, append=append):
                client, session, _ = mock_max()
                self.registry.max_client = client
                if not self.registry.get_service("sound").get("max_chat_id"):
                    self.registry.redeem_max_link_code(
                        self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
                    )
                self.registry.set_service_task_schedule_label(SUPER, "sound", "спевка", not hidden_before)
                reminder = self.reminder("спевка")
                template = "{sunday_date}" if append else "{sunday_date}\n{task_assignments}"
                self.registry.update_group_reminder(SUPER, reminder, body=template)
                assignments = {"спевка": [f"Participant {index:02} " + "A" * 230 for index in range(20)]}
                text = (
                    "28.10.2026\n" + format_task_assignments(assignments, assignment_date="28.10.2026")
                    if contextual else _render_group_reminder(
                        template, self.registry.get_group_reminder(reminder), self.registry.get_service("sound"),
                        assignments, {}, "28.10.2026",
                    )
                )
                if append:
                    text += "\n\n" + format_task_assignments(assignments, service_id="sound")
                parts = (reminder_message_parts if contextual else message_parts)(text)
                key = reminder, WEDNESDAY.isoformat(), -9001
                _, _, generation = self.registry.prepare_max_group_reminder(
                    *key, parts, run_date=WEDNESDAY, ordinary_only=False,
                )
                with self.registry._connection() as connection:
                    connection.execute("UPDATE max_group_reminder_parts SET contextual=? WHERE reminder_id=?", (contextual, reminder))
                self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
                self.registry.set_service_task_schedule_label(SUPER, "sound", "спевка", False)
                self.process(reminder, None, assignments)
                texts = [c.kwargs["json"]["text"] for c in session.request.call_args_list]
                self.assertEqual(texts, [parts[1]])
                self.assertTrue(any("Participant 19" in text for text in texts))
                self.assertFalse(self.registry.pending_max_group_reminders())
                self.registry.update_group_reminder(SUPER, reminder, enabled=False)

    def test_empty_rendered_text_does_not_send_dialog_fallback_to_either_chat(self):
        from bot.assignment_fields import AssignmentFields
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder = self.reminder(None)
        self.registry.update_group_reminder(SUPER, reminder, body="{service_assignments[kitchen]}")
        with patch("bot.app.resolve_assignment_fields", return_value=AssignmentFields(services={"kitchen": ""})):
            bot, _, notify = self.process(reminder, SUNDAY, {"звук": ["A"]}, today=SUNDAY)
        bot.send_message.assert_not_called()
        session.request.assert_not_called()
        self.assertIn("текст пуст", notify.call_args.args[2])
        self.assertFalse(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
        self.assertFalse(self.registry.pending_max_group_reminders())

    def test_empty_rendered_retry_retracts_accepted_parts(self):
        from bot.assignment_fields import AssignmentFields
        from tests.test_max_api import mock_max

        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder = self.reminder(None)
        key = reminder, SUNDAY.isoformat(), -9001
        _, _, generation = self.registry.prepare_max_group_reminder(
            *key, ["Accepted message", "Pending message"],
            run_date=SUNDAY, ordinary_only=False, grouped_text=True,
        )
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        self.registry.update_group_reminder(SUPER, reminder, body="{service_assignments[kitchen]}")
        with patch("bot.app.resolve_assignment_fields", return_value=AssignmentFields(services={"kitchen": ""})):
            bot, _, _ = self.process(reminder, None, {"звук": ["A"]}, today=SUNDAY)
        bot.send_message.assert_not_called()
        session.request.assert_called_once()
        text = session.request.call_args.kwargs["json"]["text"]
        self.assertIn("ранее отправленные части этого напоминания отменены", text)
        self.assertNotIn("Pending message", text)
        self.assertNotIn("Продолжайте диалог", text)
        self.assertFalse(self.registry.pending_max_group_reminders())
        self.assertFalse(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
        self.registry.update_group_reminder(SUPER, reminder, body="Restored current text")
        self.process(reminder, SUNDAY, {"звук": ["A"]}, today=SUNDAY)
        self.assertEqual(session.request.call_args.kwargs["json"]["text"], "Restored current text")
        self.assertTrue(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))

    def test_note_restored_during_cancellation_remains_pending_until_reconciled(self):
        from tests.test_max_api import mock_max
        for field, already_accepted in ((f, accepted) for f in ("event_notes", "informational_notes") for accepted in (False, True)):
            with self.subTest(field=field, already_accepted=already_accepted):
                client, session, response = mock_max()
                self.registry.max_client = client
                if not self.registry.get_service("sound").get("max_chat_id"):
                    self.registry.redeem_max_link_code(
                        self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
                    )
                reminder = self.reminder(None)
                self.registry.update_group_reminder(SUPER, reminder, body="{" + field + "}")
                key = reminder, SUNDAY.isoformat(), -9001
                _, _, generation = self.registry.prepare_max_group_reminder(
                    *key, ["Old note", "Pending"],
                    run_date=SUNDAY, ordinary_only=False, grouped_text=True,
                )
                self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
                note = [""]
                async def restore_after_post():
                    note[0] = "Restored note"
                    return {"message": {"body": {"mid": "accepted"}}}
                response.json.side_effect = restore_after_post
                original_prepare = self.registry.prepare_max_group_reminder
                if already_accepted:
                    parts, cursor, generation = original_prepare(
                        *key, [], run_date=SUNDAY, ordinary_only=False, grouped_text=True, cancellation=True,
                    )
                    for index in range(cursor, len(parts)):
                        self.registry.advance_max_group_reminder(*key, index, generation=generation, complete=False)
                def prepare(*args, **kwargs):
                    result = original_prepare(*args, **kwargs)
                    if already_accepted:
                        note[0] = "Restored note"
                    return result
                with patch("bot.app.resolve_event_note", side_effect=lambda *a, **k: note[0]), patch(
                    "bot.app._range_informational_notes", side_effect=lambda *a, **k: note[0],
                ), patch("bot.app.format_informational_notes", return_value=""), patch.object(
                    self.registry, "prepare_max_group_reminder", side_effect=prepare,
                ):
                    self.process(reminder, None, {"звук": ["A"]}, today=SUNDAY)
                if already_accepted:
                    session.request.assert_not_called()
                else:
                    session.request.assert_called_once()
                    self.assertIn("Больше не актуально", session.request.call_args.kwargs["json"]["text"])
                self.assertTrue(self.registry.max_group_reminder_pending(*key))
                self.assertFalse(self.registry.is_group_reminder_delivered(*key[:2], "max:-9001"))
                response.json.side_effect = None
                with patch("bot.app.resolve_event_note", return_value=note[0]), patch(
                    "bot.app._range_informational_notes", return_value=note[0],
                ), patch("bot.app.format_informational_notes", return_value=note[0]):
                    self.process(reminder, None, {"звук": ["A"]}, today=SUNDAY)
                self.assertIn("Restored note", session.request.call_args.kwargs["json"]["text"])
                self.assertFalse(self.registry.max_group_reminder_pending(*key))
                self.assertTrue(self.registry.is_group_reminder_delivered(*key[:2], "max:-9001"))
                self.registry.update_group_reminder(SUPER, reminder, enabled=False)

    def test_cancel_after_retraction_without_remaining_parts_does_not_record_delivery(self):
        reminder = self.reminder(None)
        key = reminder, SUNDAY.isoformat(), -9001
        def prepare(parts, cancellation=False):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=SUNDAY, ordinary_only=False, cancellation=cancellation,
            )
        _, _, generation = prepare(["A", "B"])
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        parts, cursor, generation = prepare(["B"])
        self.assertIn("Больше не актуально:\nA", parts[cursor])
        self.registry.advance_max_group_reminder(*key, cursor, generation=generation, complete=False)
        self.assertEqual(prepare([], cancellation=True), ([], 0, None))
        self.assertFalse(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
        self.assertFalse(self.registry.max_group_reminder_pending(*key))
        _, _, generation = prepare(["Restored"])
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=True)
        self.assertTrue(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))

    def test_short_name_changed_during_final_post_reconciles_only_visible_changes(self):
        from tests.test_max_api import mock_max

        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.registry.bind_service_member(SUPER, "sound", "Alex", 123, tasks=["звук"])
        for assigned, new_name in ((False, "New"), (True, "New"), (True, "")):
            with self.subTest(assigned=assigned, new_name=new_name):
                client, session, response = mock_max()
                self.registry.max_client = client
                reminder = self.reminder(None)
                self.registry.set_service_member_short_name(SUPER, "sound", "Alex", "Old")
                assignments = {"звук": ["Alex" if assigned else "Other"]}

                async def rename():
                    self.registry.set_service_member_short_name(SUPER, "sound", "Alex", new_name)
                    return {"message": {"body": {"mid": "accepted"}}}

                response.json.side_effect = rename
                self.process(reminder, SUNDAY, assignments, today=SUNDAY)
                session.request.assert_called_once()
                self.assertEqual(bool(self.registry.pending_max_group_reminders()), assigned)
                if assigned:
                    self.assertIn("Old", session.request.call_args.kwargs["json"]["text"])
                    response.json.side_effect = None
                    self.process(reminder, None, assignments, today=SUNDAY)
                    self.assertEqual(session.request.call_count, 2)
                    self.assertIn(new_name or "Alex", session.request.call_args.kwargs["json"]["text"])
                self.assertFalse(self.registry.pending_max_group_reminders())
                self.assertTrue(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
                self.registry.update_group_reminder(SUPER, reminder, enabled=False)

    def test_label_change_during_final_post_keeps_receipt_for_fresh_reconciliation(self):
        from tests.test_max_api import mock_max
        for restore in (False, True):
            with self.subTest(restore=restore):
                client, session, response = mock_max()
                self.registry.max_client = client
                if not self.registry.get_service("sound").get("max_chat_id"):
                    self.registry.redeem_max_link_code(
                        self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
                    )
                self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", True)
                reminder = self.reminder(None)
                async def change_after_post():
                    self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", False)
                    return {"message": {"body": {"mid": "accepted"}}}
                response.json.side_effect = change_after_post
                self.process(reminder, SUNDAY, {"звук": ["A"]}, today=SUNDAY)
                session.request.assert_called_once()
                self.assertTrue(self.registry.pending_max_group_reminders())
                self.assertFalse(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
                response.json.side_effect = None
                if restore:
                    self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", True)
                self.process(reminder, None, {"звук": ["A"]}, today=SUNDAY)
                self.assertEqual(session.request.call_count, 1 if restore else 2)
                if not restore:
                    self.assertIn("Актуальный текст", session.request.call_args.kwargs["json"]["text"])
                    self.assertNotIn("звук", session.request.call_args.kwargs["json"]["text"])
                self.assertFalse(self.registry.pending_max_group_reminders())
                self.assertTrue(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
                self.registry.update_group_reminder(SUPER, reminder, enabled=False)

    def test_manual_max_queue_rejects_empty_text_without_dialog_fallback(self):
        before = self.registry.pending_max_messages()
        for text in ("", " \n\t"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "пуст"):
                self.registry.queue_manual_max_reminder("sound", -9001, "empty", text)
        self.assertEqual(self.registry.pending_max_messages(), before)

    def test_final_receipt_rechecks_render_after_a_database_retry(self):
        from tests.test_max_api import mock_max
        client, session, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder = self.reminder(None)
        advance = self.registry.advance_max_group_reminder
        attempts = 0
        def lock_then_change_label(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                self.registry.set_service_task_schedule_label(SUPER, "sound", "звук", False)
                raise sqlite3.OperationalError("locked")
            return advance(*args, **kwargs)
        with patch.object(self.registry, "advance_max_group_reminder", side_effect=lock_then_change_label):
            self.process(reminder, SUNDAY, {"звук": ["A"]}, today=SUNDAY)
        session.request.assert_called_once()
        self.assertTrue(self.registry.pending_max_group_reminders())
        self.assertFalse(self.registry.is_group_reminder_delivered(reminder, SUNDAY.isoformat(), "max:-9001"))
        self.process(reminder, None, {"звук": ["A"]}, today=SUNDAY)
        self.assertEqual(session.request.call_count, 2)
        self.assertIn("Актуальный текст", session.request.call_args.kwargs["json"]["text"])
        self.assertFalse(self.registry.pending_max_group_reminders())

    def test_max_retry_is_removed_when_task_is_excluded_from_period(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        response.status = 503
        self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]})
        self.assertTrue(self.registry.pending_max_group_reminders())

        session.request.reset_mock()
        with patch("bot.app._ordinary_task_sources", return_value=({SUNDAY.isoformat()}, set())):
            self.process(reminder_id, None, {"спевка": ["Елисей"]})

        session.request.assert_not_called()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])

    def test_max_retry_sends_corrections_without_repeating_acknowledged_lines(self):
        reminder_id = self.reminder("спевка")
        key = (reminder_id, WEDNESDAY.isoformat(), -9001)

        def prepare(parts):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=WEDNESDAY, ordinary_only=False,
            )

        _, _, generation = prepare(["• Анна\n• Борис", "• Виктор"])
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        parts, cursor, generation = prepare(["• Борис\n• Дарья\n• Виктор"])
        self.assertIn("Больше не актуально:\n• Анна", parts[cursor])
        self.assertEqual(parts[cursor + 1], "• Дарья\n• Виктор")

        self.registry.advance_max_group_reminder(*key, cursor, generation=generation, complete=False)
        parts, cursor, generation = prepare(["• Борис\n• Елисей"])
        self.assertEqual(parts[cursor:], ["• Елисей"])

    def test_max_correction_preserves_task_context_when_people_swap(self):
        from bot.presentation import format_task_assignments

        reminder_id = self.reminder(None)
        key = (reminder_id, WEDNESDAY.isoformat(), -9001)

        def prepare(assignments):
            return self.registry.prepare_max_group_reminder(
                *key, [format_task_assignments(assignments, assignment_date="28.10.2026"), "Заметка"],
                run_date=WEDNESDAY, ordinary_only=False,
            )

        _, _, generation = prepare({"звук": ["Анна"], "сборка": ["Борис"]})
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        parts, cursor, generation = prepare({"звук": ["Борис"], "сборка": ["Анна"]})

        self.assertIn("звук: Анна", parts[cursor])
        self.assertIn("сборка: Борис", parts[cursor])
        self.assertIn("звук: Борис", parts[cursor + 1])
        self.assertIn("сборка: Анна", parts[cursor + 1])

    def test_expired_retry_is_discarded_before_reading_the_schedule(self):
        from bot import app
        from bot.service_registry import ReplacementResolutionError
        from tests.test_max_api import mock_max

        client, _, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        self.registry.prepare_max_group_reminder(
            reminder_id, SUNDAY.isoformat(), -9001, ["Напоминание"],
            run_date=WEDNESDAY, ordinary_only=False, last_day=date(2026, 11, 2),
        )
        with patch.object(app, "_range_reminder_week", side_effect=ReplacementResolutionError("test")) as read:
            self.process(reminder_id, None, {}, today=date(2026, 11, 8))

        read.assert_not_called()
        self.assertEqual(self.registry.pending_max_group_reminders(), [])

    def test_max_retry_recomputes_range_after_stored_deadline(self):
        from bot import app
        from bot.service_registry import ReplacementResolutionError
        from tests.test_max_api import mock_max

        client, _, _ = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        self.registry.prepare_max_group_reminder(
            reminder_id, SUNDAY.isoformat(), -9001, ["Напоминание"],
            run_date=WEDNESDAY, ordinary_only=False, last_day=SUNDAY,
        )
        with patch.object(app, "_range_reminder_week", side_effect=ReplacementResolutionError("test")) as read:
            _, _, notify = self.process(reminder_id, None, {}, today=date(2026, 11, 2))

        read.assert_called_once()
        notify.assert_not_awaited()
        self.assertEqual(len(self.registry.pending_max_group_reminders()), 1)

    def test_max_retry_keeps_repeated_lines_in_template_order(self):
        key = self.reminder(None), SUNDAY.isoformat(), -9001

        def prepare(parts):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=WEDNESDAY, ordinary_only=False,
            )

        prepare(["Старая версия"])
        current = ["Первая смена\nБоковой вход", "Вторая смена\nБоковой вход"]
        parts, cursor, generation = prepare(current)
        self.assertEqual((parts, cursor), (current, 0))

        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        updated = ["Первая смена\nБоковой вход\nТретья смена\nБоковой вход"]
        parts, cursor, generation = prepare(updated)
        self.assertEqual(parts[cursor:], ["Третья смена\nБоковой вход"])

    def test_max_retry_withdraws_a_split_legacy_line_once(self):
        key = self.reminder(None), SUNDAY.isoformat(), -9001

        def prepare(parts):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=WEDNESDAY, ordinary_only=False,
            )

        legacy_line = "А" * 3901
        _, _, generation = prepare([legacy_line, "Старый текст"])
        self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
        parts, cursor, generation = prepare(["Новое назначение"])
        self.assertEqual(len(parts[cursor:]), 3)
        self.registry.advance_max_group_reminder(*key, cursor, generation=generation, complete=False)
        parts, cursor, generation = prepare(["Другое назначение"])
        self.assertIn("Больше не актуально", parts[cursor])
        self.assertEqual(parts[cursor + 1:], ["Другое назначение"])
        self.registry.advance_max_group_reminder(*key, cursor, generation=generation, complete=False)
        parts, cursor, generation = prepare(["Последнее назначение"])
        self.assertEqual(parts[cursor:], ["Последнее назначение"])

    def test_max_ignores_acknowledgement_for_recreated_or_updated_queue(self):
        key = self.reminder(None), SUNDAY.isoformat(), -9001

        def prepare(parts):
            return self.registry.prepare_max_group_reminder(
                *key, parts, run_date=WEDNESDAY, ordinary_only=False,
            )

        original = ["Первая часть", "Следующая часть"]
        _, _, old_generation = prepare(original)
        self.registry.discard_max_group_reminder(*key)
        _, _, generation = prepare(original)
        self.assertNotEqual(generation, old_generation)
        self.assertFalse(self.registry.advance_max_group_reminder(
            *key, 0, generation=old_generation, complete=True,
        ))
        self.assertEqual(prepare(original), (original, 0, generation))
        self.assertFalse(self.registry.is_group_reminder_delivered(*key[:2], "max:-9001"))

        updated = ["Новая часть"]
        _, _, updated_generation = prepare(updated)
        self.assertFalse(self.registry.advance_max_group_reminder(
            *key, 0, generation=generation, complete=False,
        ))
        self.assertEqual(prepare(updated), (updated, 0, updated_generation))

    def test_max_upgrade_assigns_generation_to_pending_parts(self):
        key = self.reminder(None), SUNDAY.isoformat(), -9001
        self.registry.prepare_max_group_reminder(
            *key, ["Напоминание"], run_date=WEDNESDAY, ordinary_only=False,
        )
        with self.registry._connection() as connection:
            connection.execute("ALTER TABLE max_group_reminder_parts DROP COLUMN generation")
        self.registry.initialize(SUPER, -10001)

        self.assertRegex(self.registry.prepare_max_group_reminder(
            *key, ["Напоминание"], run_date=WEDNESDAY, ordinary_only=False,
        )[2], r"^[0-9a-f]{32}$")

    def test_slow_max_reminder_chat_does_not_block_another_chat(self):
        from bot.app import _retry_max_group_reminders

        release = asyncio.Event()
        fast_done = asyncio.Event()
        reminders = [
            {"chat_id": -9001, "service_id": "sound", "reminder_id": 1, "run_date": "2026-10-28"},
            {"chat_id": -9002, "service_id": "assembly", "reminder_id": 2, "run_date": "2026-10-28"},
        ]

        async def send(service_id, reminder_id, run_date, *, max_retry):
            if reminder_id == 1:
                await release.wait()
            else:
                fast_done.set()

        async def run():
            registry = SimpleNamespace(pending_max_group_reminders=lambda: reminders)
            task = asyncio.create_task(_retry_max_group_reminders(registry, send))
            try:
                await asyncio.wait_for(fast_done.wait(), timeout=1)
                self.assertFalse(task.done())
            finally:
                release.set()
                await task

        asyncio.run(run())

    def test_max_retry_poll_accepts_new_chat_while_previous_chat_is_active(self):
        from bot.app import _retry_max_group_reminders

        release_slow = asyncio.Event()
        fast_done = asyncio.Event()
        reminders = [{"chat_id": -9001, "service_id": "sound", "reminder_id": 1,
                      "run_date": WEDNESDAY.isoformat()}]

        async def send(service_id, reminder_id, run_date, *, max_retry):
            if reminder_id == 1:
                await release_slow.wait()
            else:
                fast_done.set()

        async def run():
            registry = SimpleNamespace(pending_max_group_reminders=lambda: reminders)
            active = {}
            slots = asyncio.Semaphore(4)
            await _retry_max_group_reminders(registry, send, active=active, slots=slots)
            try:
                reminders.append({"chat_id": -9002, "service_id": "assembly", "reminder_id": 2,
                                  "run_date": WEDNESDAY.isoformat()})
                await _retry_max_group_reminders(registry, send, active=active, slots=slots)
                await asyncio.wait_for(fast_done.wait(), timeout=1)
                self.assertFalse(active[-9001].done())
            finally:
                release_slow.set()
                await asyncio.gather(*active.values())

        asyncio.run(run())

    def test_group_reminder_max_rechecks_rule_during_rate_limit_wait(self):
        from tests.test_max_api import mock_max

        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        self.registry.set_group_chat(SUPER, "sound", None, enabled=True)
        for setting in ("enabled", "period"):
            with self.subTest(setting=setting):
                client, session, _ = mock_max()
                self.registry.max_client = client
                reminder_id = self.reminder("спевка")

                async def change_rule_during_wait(_delay):
                    client._next_send.clear()
                    if setting == "enabled":
                        self.registry.update_group_reminder(SUPER, reminder_id, enabled=False)
                    else:
                        self.registry.set_group_reminder_period(
                            SUPER, reminder_id, date(2026, 11, 8), None, today=WEDNESDAY,
                        )

                long_names = [f"Участник {index:02} " + "А" * 230 for index in range(20)]
                with patch("bot.max_api.asyncio.sleep", side_effect=change_rule_during_wait) as wait:
                    self.process(reminder_id, WEDNESDAY, {"спевка": long_names})
                wait.assert_awaited_once()
                session.request.assert_called_once()
                self.assertFalse(self.registry.is_group_reminder_delivered(
                    reminder_id, WEDNESDAY.isoformat(), "max:-9001",
                ))
                self.registry.update_group_reminder(SUPER, reminder_id, enabled=False)

    def test_telegram_sends_before_assignments_change_during_max_request(self):
        from bot import app
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        current = ("старые назначения",)

        sends = []
        async def change_assignments():
            sends.append(("max", -9001))
            nonlocal current
            current = ("новые назначения",)
            return {"message": {"body": {"mid": "m"}}}

        response.json.side_effect = change_assignments
        with patch.object(app, "_approved_assignments_state", side_effect=lambda *args: current):
            bot, _, _ = self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]}, sends=sends)
        session.request.assert_called_once()
        bot.send_message.assert_awaited_once()
        self.assertEqual(sends, [("telegram", -20002), ("max", -9001)])
        self.assertFalse(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "max:-9001",
        ))
        self.assertTrue(self.registry.pending_max_group_reminders())
        with patch.object(app, "_approved_assignments_state", side_effect=lambda *args: current):
            retry, _, _ = self.process(reminder_id, None, {"спевка": ["Елисей"]})
        retry.send_message.assert_not_awaited()
        session.request.assert_called_once()
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "max:-9001",
        ))
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "group:-20002",
        ))

    def test_telegram_sends_before_replacement_during_max_request(self):
        from tests.test_max_api import mock_max

        client, session, response = mock_max()
        self.registry.max_client = client
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        reminder_id = self.reminder("спевка")
        self.registry.update_group_reminder(
            SUPER, reminder_id, body="{sunday_date}\n{task_assignments}",
        )

        sends = []
        async def replace_assignee():
            sends.append(("max", -9001))
            self.registry.set_replacement(
                "sound", WEDNESDAY.isoformat(), "спевка", "Елисей", "Иван",
                None, "", "admin", SUPER,
            )
            return {"message": {"body": {"mid": "m"}}}

        response.json.side_effect = replace_assignee
        bot, _, _ = self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]}, sends=sends)
        session.request.assert_called_once()
        bot.send_message.assert_awaited_once()
        self.assertEqual(sends, [("telegram", -20002), ("max", -9001)])
        self.assertTrue(self.registry.is_group_reminder_delivered(
            reminder_id, WEDNESDAY.isoformat(), "group:-20002",
        ))

    def test_telegram_reminder_keeps_legacy_positive_chat_address(self):
        self.registry.set_group_chat(SUPER, "sound", 20002, enabled=True)
        bot, _, _ = self.process(self.reminder("спевка"), WEDNESDAY, {"спевка": ["Елисей"]})
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], 20002)

    def test_telegram_sends_before_rule_changes_during_max_request(self):
        from tests.test_max_api import mock_max

        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
        )
        for setting in ("enabled", "period", "template"):
            with self.subTest(setting=setting):
                client, session, response = mock_max()
                self.registry.max_client = client
                reminder_id = self.reminder("спевка")

                sends = []
                async def change_rule():
                    sends.append(("max", -9001))
                    if setting == "enabled":
                        self.registry.update_group_reminder(SUPER, reminder_id, enabled=False)
                    elif setting == "period":
                        self.registry.set_group_reminder_period(
                            SUPER, reminder_id, date(2026, 11, 8), None, today=WEDNESDAY,
                        )
                    else:
                        self.registry.update_group_reminder(SUPER, reminder_id, body="Новый текст {task_responsibles}")
                    return {"message": {"body": {"mid": "m"}}}

                response.json.side_effect = change_rule
                bot, _, _ = self.process(reminder_id, WEDNESDAY, {"спевка": ["Елисей"]}, sends=sends)
                session.request.assert_called_once()
                bot.send_message.assert_awaited_once()
                self.assertEqual(sends, [("telegram", -20002), ("max", -9001)])
                self.assertEqual(self.registry.is_group_reminder_delivered(
                    reminder_id, WEDNESDAY.isoformat(), "max:-9001",
                ), setting != "template")
                if setting == "template":
                    self.assertTrue(self.registry.pending_max_group_reminders())
                    response.json.side_effect = None
                    retry, _, _ = self.process(reminder_id, None, {"спевка": ["Елисей"]})
                    retry.send_message.assert_not_awaited()
                    self.assertIn("Новый текст", session.request.call_args.kwargs["json"]["text"])
                    self.assertFalse(self.registry.pending_max_group_reminders())
                    self.assertTrue(self.registry.is_group_reminder_delivered(
                        reminder_id, WEDNESDAY.isoformat(), "max:-9001",
                    ))
                self.assertTrue(self.registry.is_group_reminder_delivered(
                    reminder_id, WEDNESDAY.isoformat(), "group:-20002",
                ))
                self.registry.update_group_reminder(SUPER, reminder_id, enabled=False)

    def test_registry_returns_task_day(self):
        rehearsal = self.reminder("спевка")
        sound = self.reminder("звук")
        common = self.reminder(None)
        days = {
            item["id"]: item["task_day"]
            for item in self.registry.list_group_reminders("sound")
        }
        self.assertEqual(days[rehearsal], -4)
        self.assertIsNone(days[sound])
        self.assertIsNone(days[common])
        self.assertEqual(
            self.registry.get_group_reminder(rehearsal)["task_day"], -4
        )

    def test_expiry_waits_for_task_day_of_last_week(self):
        self.registry.set_service_task_day(SUPER, "sound", "сборка", 1)
        monday = self.reminder("сборка")
        common = self.reminder(None)
        for reminder_id in (monday, common):
            self.registry.set_group_reminder_period(
                SUPER, reminder_id, date(2026, 10, 25), date(2026, 11, 1),
                today=date(2026, 10, 20),
            )
        # Понедельник 02.11 — последний день задачи «сборка» (вс +1).
        self.assertEqual(
            self.registry.disable_expired_group_reminders(date(2026, 11, 2)),
            [common],
        )
        self.assertEqual(
            self.registry.disable_expired_group_reminders(date(2026, 11, 3)),
            [monday],
        )

    def test_period_may_end_with_current_task_week(self):
        # Пятница после воскресенья (вс +5): во вторник 03.11 неделя
        # 01.11 ещё идёт — окончание «по 01.11» допустимо.
        self.registry.set_service_task_day(SUPER, "sound", "сборка", 5)
        friday = self.reminder("сборка")
        common = self.reminder(None)
        tuesday = date(2026, 11, 3)
        self.registry.set_group_reminder_period(
            SUPER, friday, None, date(2026, 11, 1), today=tuesday,
        )
        self.assertEqual(
            self.registry.get_group_reminder(friday)["active_until"],
            "2026-11-01",
        )
        with self.assertRaisesRegex(ValueError, "уже прошло"):
            self.registry.set_group_reminder_period(
                SUPER, common, None, date(2026, 11, 1), today=tuesday,
            )

    def test_range_period_stays_active_through_the_approved_window(self):
        self.registry.set_responsible_contact(
            SUPER, "sound", "звук", "Алексей", 501,
        )
        sunday = "2026-11-01"
        slots = {sunday: {"звук": ["Алексей"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday],
            tasks=[{
                "name": "звук", "needed": 1, "max": 1,
                "window": [1, 2], "default_day": 1,
            }],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", "2026-11", slots,
            chat_id=None, message_id=None,
            approved_slot_days={sunday: {"звук": {"Алексей": 1}}},
        )
        reminder_id = self.reminder(None)
        reminder = self.registry.get_group_reminder(reminder_id)
        period = {
            **reminder,
            "active_from": None,
            "active_until": sunday,
        }
        offsets = group_reminder_period_offsets(self.registry, period)
        self.registry.set_group_reminder_period(
            SUPER, reminder_id, None, date.fromisoformat(sunday),
            today=date(2026, 10, 20),
            period_end_offset=offsets[1],
        )

        self.assertEqual(offsets, (0, 2))
        self.assertEqual(
            group_reminder_period_status(
                self.registry, self.registry.get_group_reminder(reminder_id),
                date(2026, 11, 3),
            ),
            "active",
        )
        self.assertEqual(
            group_reminder_occurrence(
                datetime(2026, 10, 31, 9, 0, tzinfo=TZ),
                self.registry.get_group_reminder(reminder_id),
                self.registry, "sound",
            ),
            (date(2026, 11, 1), date(2026, 11, 1), date(2026, 11, 1)),
        )
        self.assertEqual(
            self.registry.disable_expired_group_reminders(
                date(2026, 11, 3), {reminder_id: offsets[1]},
            ),
            [],
        )
        self.assertEqual(
            self.registry.disable_expired_group_reminders(
                date(2026, 11, 4), {reminder_id: offsets[1]},
            ),
            [reminder_id],
        )

    def test_preview_does_not_restore_suppressed_ordinary_occurrence(self):
        from bot import app

        reminder_id = self.reminder(None)
        credentials = SimpleNamespace(
            admin_tg_id=SUPER, yandex_public_url="unused",
        )
        with patch(
            "bot.app.group_reminder_occurrence", return_value=None,
        ), patch(
            "bot.app.reminder_occurrence",
            side_effect=AssertionError("ordinary fallback was called"),
        ):
            with self.assertRaisesRegex(ValueError, "Период напоминания завершён"):
                asyncio.run(app.get_group_reminder_preview(
                    reminder_id, credentials, self.tmp, TZ, self.registry,
                    MagicMock(),
                ))

    def test_common_reminder_skips_rehearsal_wednesday(self):
        reminder_id = self.reminder(None)
        bot, load, notify = self.process(
            reminder_id, WEDNESDAY, {"спевка": ["Елисей"]}
        )
        load.assert_not_awaited()
        notify.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        bot, load, _ = self.process(
            reminder_id, SUNDAY, {"звук": ["Василий"]}
        )
        self.assertEqual(load.await_args.kwargs["only_date"], SUNDAY)
        bot.send_message.assert_awaited()

    def test_range_group_report_separates_window_and_fixed_day(self):
        from bot import app, schedule_plan
        from bot.excel_parser import RosterMember

        self.registry.set_service_task_enabled(SUPER, "sound", "спевка", False)
        self.registry.set_service_task_enabled(SUPER, "sound", "сборка", False)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Анна", ("звук",)),
            RosterMember("Борис", ("звук",)),
            RosterMember("Виктор", ("звук",)),
        ]})
        for name, user_id in (("Анна", 501), ("Борис", 502), ("Виктор", 503)):
            self.registry.set_responsible_contact(SUPER, "sound", "звук", name, user_id)
        self.registry.set_service_member_day(SUPER, "sound", "Анна", -5)
        self.registry.set_readiness_settings(SUPER, "sound", day_from=-3, day_to=1)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11),
            None, MagicMock(),
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Анна", "Борис"]
        plan = self.registry.set_schedule_slots(SUPER, "sound", "2026-11", slots)
        people = self.registry.readiness_people("sound")
        self.registry.approve_schedule_plan(
            SUPER, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        reminder_id = self.reminder(None, days=1)
        credentials = SimpleNamespace(
            admin_tg_id=SUPER,
            yandex_public_url="https://example.invalid/schedule",
        )
        self.registry.update_group_reminder(
            SUPER, reminder_id,
            body="{sunday_date}\n{task_assignments}\n{informational_notes}",
        )
        self.registry.save_schedule_notes(
            hashlib.sha256(credentials.yandex_public_url.encode()).hexdigest(),
            "digest",
            [["sound", "2026-10-29", "Примечание", "Вход со двора"]],
        )
        with patch("bot.app.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 10, 28, 9, tzinfo=TZ)
            preview = asyncio.run(app.get_group_reminder_preview(
                reminder_id, credentials, self.tmp, TZ, self.registry,
                MagicMock(),
            ))
        self.assertTrue(preview["has_data"], preview.get("error"))
        self.assertEqual(preview["period"], "29.10 (чт) – 02.11 (пн)")
        from bot.ui import plain_text
        preview_text = plain_text(preview["text"])
        self.assertIn("звук — 27.10 (вт)\n• Анна", preview_text)
        self.assertIn("звук — 29.10 (чт) – 02.11 (пн)\n• Борис", preview_text)
        self.assertIn("Вход со двора", preview_text)
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
            edit_message_text=AsyncMock(),
        )
        logger = MagicMock()
        replacement_applied = False

        async def send_group_then_replace(send, chat_id, text, service, **kwargs):
            nonlocal replacement_applied
            await send(chat_id, text, **kwargs)
            if not replacement_applied:
                replacement_applied = True
                self.registry.set_replacement(
                    "sound", "2026-10-29", "звук", "Борис", "Виктор",
                    503, "", "admin", SUPER,
                )

        async def run():
            with patch.object(
                app, "send_to_service_group", side_effect=send_group_then_replace,
            ), patch.object(
                app, "_notify_admin", new=AsyncMock(),
            ) as notify:
                first_day = date(2026, 10, 31)
                with patch.object(
                    app, "_range_report_assignments", side_effect=OSError("test"),
                ):
                    await app._process_service_reminder(
                        bot, credentials, self.tmp, TZ, self.registry, "sound",
                        reminder_id, logger, logger, run_date=first_day,
                    )
                self.assertEqual(
                    self.registry.list_pending_range_reports(), [("sound", "2026-11-01")],
                )
                await app._send_range_report(
                    bot, self.registry, "sound", "2026-11-01", SUPER, logger,
                )
                self.assertEqual(self.registry.list_pending_range_reports(), [])
                for day in (date(2026, 10, 31), date(2026, 10, 31), date(2026, 11, 1)):
                    await app._process_service_reminder(
                        bot, credentials, self.tmp, TZ,
                        self.registry, "sound", reminder_id, logger, logger,
                        run_date=day,
                    )
                bot.send_message.assert_awaited()
                self.assertEqual(bot.send_message.await_count, 2)
                group_text = bot.send_message.await_args_list[0].args[1]
                report_text = plain_text(bot.send_message.await_args_list[1].args[1])
                self.assertIn("звук — 27.10 (вт)", group_text)
                self.assertIn(">Анна</a>", group_text)
                self.assertIn("звук — 29.10 (чт) – 02.11 (пн)", group_text)
                self.assertIn(">Борис</a>", group_text)
                self.assertNotIn("Виктор", group_text)
                self.assertIn("Вход со двора", group_text)
                self.assertIn("📅 27.10 (вт)", report_text)
                self.assertIn("📆 29.10 (чт) – 02.11 (пн)", report_text)
                self.assertIn("Анна (звук)", report_text)
                self.assertIn("Виктор (звук)", report_text)
                self.assertNotIn("Борис", report_text)
                self.assertEqual(bot.edit_message_text.await_count, 2)
                saved = self.registry.list_admin_reports(
                    "sound", "2026-11-01#range",
                )
                self.assertEqual(saved[0]["source_sunday"], "2026-11-01")
                self.assertEqual(
                    set(saved[0]["assignments"]),
                    {"2026-10-27", "2026-10-29"},
                )
                self.registry.set_confirmation(
                    "sound", "2026-10-29", "звук", 503, "confirmed",
                )
                from bot.admin_report import refresh_admin_reports
                await refresh_admin_reports(
                    bot, self.registry, "sound", date(2026, 10, 29),
                    SUPER, logger, 4096, task="звук",
                )
                self.assertEqual(bot.edit_message_text.await_count, 3)
                self.assertIn(
                    "подтвердил(а)",
                    plain_text(bot.edit_message_text.await_args.args[0]),
                )
                notify.assert_not_awaited()

        asyncio.run(run())

    def test_ordinary_and_range_reminders_keep_both_deliveries_at_shared_anchor(self):
        from bot import app

        for sunday, task, assignee in (
            ("2026-11-29", {"day": 5}, "Анна"),
            ("2026-12-06", {"window": [-2, -1], "default_day": -2}, "Борис"),
        ):
            month = sunday[:7]
            slots = {sunday: {"звук": [assignee]}}
            self.registry.save_schedule_draft(
                "sound", month, run_id=None, dates=[sunday],
                tasks=[{"name": "звук", "needed": 1, "max": 1, **task}],
                slots=slots, last_served={},
            )
            self.registry.approve_schedule_plan(
                SUPER, "sound", month, slots, chat_id=None, message_id=None,
            )
        self.registry.set_replacement(
            "sound", "2026-12-04", "звук", "Борис", "Катя",
            505, "", "admin", SUPER,
        )
        credentials = SimpleNamespace(admin_tg_id=SUPER, yandex_public_url="unused")
        logger = MagicMock()

        async def run():
            for period, expected in (
                (date(2026, 11, 29), ["Анна"]),
                (date(2026, 12, 6), ["Катя"]),
                (None, ["Анна", "Катя"]),
            ):
                reminder_id = self.reminder("звук")
                self.registry.update_group_reminder(
                    SUPER, reminder_id, body="{task_assignments}",
                )
                self.registry.set_group_reminder_period(
                    SUPER, reminder_id, period, period, today=date(2026, 11, 20),
                )
                if period == date(2026, 11, 29):
                    reminder = self.registry.get_group_reminder(reminder_id)
                    self.assertEqual(
                        group_reminder_period_offsets(self.registry, reminder)[1], 5,
                    )
                bot = SimpleNamespace(
                    send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
                    edit_message_text=AsyncMock(),
                )
                await app._process_service_reminder(
                    bot, credentials, self.tmp, TZ, self.registry, "sound",
                    reminder_id, logger, logger, run_date=date(2026, 12, 4),
                )
                messages = [
                    call.args[1] for call in bot.send_message.await_args_list
                    if call.args[0] == -20002
                ]
                self.assertEqual(len(messages), len(expected), messages)
                for name, message in zip(expected, messages):
                    self.assertIn(name, message)
                    self.assertNotIn("Катя" if name == "Анна" else "Анна", message)
                for occurrence, name in (("2026-12-04", "Анна"), ("2026-12-06", "Катя")):
                    self.assertEqual(self.registry.is_group_reminder_delivered(
                        reminder_id, occurrence, "group:-20002",
                    ), name in expected)
                self.registry.delete_group_reminder(SUPER, reminder_id)

            bot.edit_message_text.reset_mock()
            from bot.admin_report import refresh_admin_reports

            await refresh_admin_reports(
                bot, self.registry, "sound", date(2026, 12, 4),
                SUPER, logger, 4096, task="звук",
            )
            self.assertEqual(bot.edit_message_text.await_count, 2)
            for call, name, other in zip(
                bot.edit_message_text.await_args_list, ("Катя", "Анна"), ("Анна", "Катя"),
            ):
                self.assertIn(name, call.args[0])
                self.assertNotIn(other, call.args[0])

        asyncio.run(run())

    def test_range_report_clears_only_the_generation_sent(self):
        from bot import app

        service = "sound"
        sunday = "2026-11-01"
        first = self.reminder(None, days=1)
        second = self.reminder(None, days=2)

        def queue(reminder_id):
            self.registry.mark_group_reminder_delivered(
                reminder_id, sunday, "group:-20002", queue_range_report=True,
            )

        async def run():
            bot = SimpleNamespace()
            logger = MagicMock()
            old = {sunday: {"звук": ["Анна"]}}
            new = {sunday: {"звук": ["Борис"]}}

            async def send(*args, **kwargs):
                if args[4] == old:
                    queue(second)
                    await app._send_range_report(
                        bot, self.registry, service, sunday, SUPER, logger,
                    )
                return True

            queue(first)
            with patch.object(
                app, "_range_report_assignments", side_effect=[old, new],
            ) as load, patch.object(app, "send_admin_reports", side_effect=send) as deliver:
                await app._send_range_report(
                    bot, self.registry, service, sunday, SUPER, logger,
                )
                self.assertEqual(self.registry.list_pending_range_reports(), [(service, sunday)])
                await app._send_range_report(
                    bot, self.registry, service, sunday, SUPER, logger,
                )
                self.assertEqual(self.registry.list_pending_range_reports(), [])
                self.assertEqual([call.args[4] for call in deliver.await_args_list], [old, new])
                day = date.fromisoformat(sunday)
                self.assertEqual(load.call_args_list, [call(self.registry, service, day)] * 2)
                self.assertEqual(deliver.await_args_list, [
                    call(
                        bot, self.registry, self.registry.get_service(service), day,
                        payload, SUPER, logger, app.TELEGRAM_TEXT_LIMIT,
                        source_sunday=sunday,
                    )
                    for payload in (old, new)
                ])

        asyncio.run(run())

    def test_ordinary_reminders_from_two_weeks_share_one_admin_report(self):
        from bot import app
        from bot.admin_report import refresh_admin_reports
        from bot.ui import plain_text

        anchor = date(2026, 12, 4)
        credentials = SimpleNamespace(admin_tg_id=SUPER, yandex_public_url="unused")
        bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
            edit_message_text=AsyncMock(),
        )
        logger = MagicMock()
        self.registry.set_service_task_day(SUPER, "sound", "звук", 5)
        weeks = [("2026-11-29", 5, "Анна"), ("2026-12-06", -2, "Борис")]
        for sunday, offset, name in weeks:
            month = sunday[:7]
            slots = {sunday: {"звук": [name]}}
            self.registry.save_schedule_draft(
                "sound", month, run_id=None, dates=[sunday],
                tasks=[{"name": "звук", "needed": 1, "max": 1, "day": offset}],
                slots=slots, last_served={},
            )
            self.registry.approve_schedule_plan(
                SUPER, "sound", month, slots, chat_id=None, message_id=None,
            )
        self.registry.set_replacement(
            "sound", anchor.isoformat(), "звук", "Борис", "Катя",
            505, "", "admin", SUPER,
        )

        async def run():
            for sunday, _, name in weeks:
                reminder_id = self.reminder("звук")
                self.registry.update_group_reminder(
                    SUPER, reminder_id, body="{task_assignments}",
                )
                end = date.fromisoformat(sunday)
                self.registry.set_group_reminder_period(
                    SUPER, reminder_id, end, end, today=date(2026, 11, 20),
                )
                if name == "Анна":
                    with patch("bot.app.datetime", wraps=datetime) as clock:
                        clock.now.return_value = datetime(2026, 12, 4, 9, tzinfo=TZ)
                        preview = await app.get_group_reminder_preview(
                            reminder_id, credentials, self.tmp, TZ, self.registry, logger,
                        )
                        self.assertTrue(preview["has_data"], preview["error"])
                        preview_text = plain_text(preview["text"])
                        self.assertIn("Анна", preview_text)
                        self.assertNotIn("Катя", preview_text)
                        fields_preview = await app.get_group_reminder_preview(
                            reminder_id, credentials, self.tmp, TZ, self.registry, logger,
                            body="{week_task_assignments}",
                        )
                        self.assertTrue(fields_preview["has_data"], fields_preview["error"])
                        self.assertIsNone(fields_preview["source_sunday"])
                        self.assertEqual(fields_preview["assignment_source_sunday"], sunday)
                        self.assertIn("Анна", plain_text(fields_preview["text"]))
                        self.assertNotIn("Катя", plain_text(fields_preview["text"]))
                        self.registry.set_group_reminder_period(
                            SUPER, reminder_id, end, None, today=date(2026, 11, 20),
                        )
                        preview = await app.get_group_reminder_preview(
                            reminder_id, credentials, self.tmp, TZ, self.registry, logger,
                        )
                        self.assertIn("Анна", plain_text(preview["text"]))
                        self.assertIn("Катя", plain_text(preview["text"]))
                        self.registry.set_group_reminder_period(
                            SUPER, reminder_id, end, end, today=date(2026, 11, 20),
                        )
                await app._process_service_reminder(
                    bot, credentials, self.tmp, TZ, self.registry, "sound",
                    reminder_id, logger, logger, run_date=anchor,
                )
                self.assertTrue(self.registry.is_group_reminder_delivered(
                    reminder_id, anchor.isoformat(), "group:-20002",
                ))
                self.registry.delete_group_reminder(SUPER, reminder_id)
            await refresh_admin_reports(
                bot, self.registry, "sound", anchor, SUPER, logger, 4096, task="звук",
            )
            self.registry.approve_schedule_plan(
                SUPER, "sound", "2026-12", {"2026-12-06": {"звук": []}},
                chat_id=None, message_id=None,
            )
            await refresh_admin_reports(
                bot, self.registry, "sound", anchor, SUPER, logger, 4096, task="звук",
            )

        asyncio.run(run())
        messages = [
            plain_text(call.args[1]) for call in bot.send_message.await_args_list
            if call.args[0] == -20002
        ]
        self.assertEqual(len(messages), 2)
        self.assertIn("Анна", messages[0])
        self.assertNotIn("Катя", messages[0])
        self.assertIn("Катя", messages[1])
        self.assertNotIn("Анна", messages[1])
        self.assertEqual(bot.send_message.await_count, 3)
        self.assertEqual(bot.edit_message_text.await_count, 3)
        for call in bot.edit_message_text.await_args_list[:2]:
            report = plain_text(call.args[0])
            self.assertIn("Анна", report)
            self.assertIn("Катя", report)
            self.assertNotIn("Борис", report)
        updated = plain_text(bot.edit_message_text.await_args.args[0])
        self.assertIn("Анна", updated)
        self.assertNotIn("Катя", updated)
        stored = self.registry.list_admin_reports("sound", anchor.isoformat())
        self.assertEqual(stored[0]["assignments"]["звук"]["names"], ["Анна"])
        logger.exception.assert_not_called()

    def test_range_group_text_keeps_both_roles_for_same_substitute(self):
        from bot import app, schedule_plan

        self.registry.set_service_task_enabled(SUPER, "sound", "спевка", False)
        self.registry.set_service_task_enabled(SUPER, "sound", "сборка", False)
        self.registry.set_responsible_contact(SUPER, "sound", "звук", "A", 501)
        self.registry.set_responsible_contact(SUPER, "sound", "звук", "B", 502)
        sunday = date(2026, 11, 1)
        slots = {sunday.isoformat(): {"звук": ["A", "B"]}}
        tasks = [{
            "name": "звук", "needed": 1, "max": 2,
            "window": [-3, 1], "default_day": -3,
        }]
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday.isoformat()],
            tasks=tasks, slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={
                sunday.isoformat(): {"звук": {"A": -3, "B": -3}},
            },
            approved_fixed_days={sunday.isoformat(): {"звук": {"A": -3}}},
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "A", "B", 502, "", "admin", SUPER,
        )
        snapshot = schedule_plan.approved_range_week(self.registry, "sound", sunday)
        contacts_by_name = {
            (contact["task"], contact["name"]): contact
            for contact in self.registry.list_responsible_contacts(SUPER, "sound")
        }
        from bot.ui import plain_text

        text = plain_text(app._range_group_assignment_text(
            self.registry, "sound", sunday, snapshot, contacts_by_name,
        ))
        self.assertEqual(
            text.splitlines(), ["🎚️ звук — 29.10 (чт)", "• B", "", "🎚️ звук — 29.10 (чт) – 02.11 (пн)", "• B"],
        )
        from bot.admin_report import report_text

        report = plain_text(report_text(
            self.registry, self.registry.get_service("sound"), sunday,
            app._range_report_assignments(self.registry, "sound", sunday),
            SUPER, 4096, "{task_assignments}", source_sunday=sunday.isoformat(),
        ))
        self.assertIn("📅 29.10 (чт)", report)
        self.assertIn("📆 29.10 (чт) – 02.11 (пн)", report)
        self.assertEqual(report.splitlines().count("• B"), 2)

    def test_range_group_shares_one_interval_and_keeps_fixed_day_separate(self):
        from bot import app
        from bot.ui import plain_text

        day = SUNDAY - timedelta(days=3)
        snapshot = ((-3, 1), "звук", {day: {"звук": ["A", "B", "C"]}})
        roles = {(day, "A"): (False,), (day, "B"): (False,), (day, "C"): (True,)}
        with patch.object(app, "range_assignment_roles", return_value=roles):
            text = plain_text(app._range_group_assignment_text(
                self.registry, "sound", SUNDAY, snapshot, {},
            ))
        self.assertEqual(text.count("29.10 (чт) – 02.11 (пн)"), 1)
        self.assertIn("звук — 29.10 (чт) – 02.11 (пн)\n• A\n• B", text)
        self.assertIn("звук — 29.10 (чт)\n• C", text)

    def test_removed_member_keeps_fixed_date_in_approved_range(self):
        from bot import app, schedule_plan
        from bot.ui import plain_text

        self.registry.set_responsible_contact(SUPER, "sound", "звук", "Анна", 501)
        sunday = date(2026, 11, 1)
        sunday_iso = sunday.isoformat()
        slots = {sunday_iso: {"звук": ["Анна"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[sunday_iso],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-3, 1]}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", "2026-11", slots, chat_id=None, message_id=None,
            approved_slot_days={sunday_iso: {"звук": {"Анна": -5}}},
            approved_fixed_days={sunday_iso: {"звук": {"Анна": -5}}},
        )
        self.registry.remove_service_member(SUPER, "sound", "Анна")
        self.assertNotIn("Анна", {person["key"] for person in self.registry.readiness_people("sound")})
        snapshot = schedule_plan.approved_range_week(self.registry, "sound", sunday)
        self.assertEqual(
            schedule_plan.range_assignment_roles(self.registry, "sound", sunday, snapshot),
            {(date(2026, 10, 27), "Анна"): (True,)},
        )
        text = plain_text(app._range_group_assignment_text(
            self.registry, "sound", sunday, snapshot, {},
        ))
        self.assertIn("звук — 27.10 (вт)\n• Анна", text)

    def test_empty_range_does_not_send_group_reminder(self):
        from bot import app

        reminder_id = self.reminder(None)
        snapshot = ((-3, 1), "звук", {date(2026, 10, 29): {"звук": []}})
        bot = SimpleNamespace(send_message=AsyncMock())
        logger = MagicMock()

        async def run():
            with patch.object(
                app, "_range_reminder_week",
                return_value=(SUNDAY, snapshot),
            ), patch.object(
                app, "approved_range_week", return_value=snapshot,
            ), patch.object(
                app, "_has_approved_schedule_for_event", return_value=True,
            ), patch.object(
                app, "_range_report_assignments", return_value={},
            ), patch.object(
                app, "_notify_admin", new=AsyncMock(return_value=True),
            ) as notify, patch.object(
                app, "send_admin_reports", new=AsyncMock(),
            ) as reports:
                await app._process_service_reminder(
                    bot, SimpleNamespace(admin_tg_id=SUPER), self.tmp, TZ,
                    self.registry, "sound", reminder_id, logger, logger,
                    run_date=date(2026, 10, 29),
                )
                bot.send_message.assert_not_awaited()
                reports.assert_not_awaited()
                notify.assert_awaited_once()

        asyncio.run(run())

    def test_sunday_task_reminder_no_warning_on_wednesday(self):
        reminder_id = self.reminder("звук")
        bot, load, notify = self.process(
            reminder_id, WEDNESDAY, {"спевка": ["Елисей"]}
        )
        # В среду звука нет — ни отправки, ни ⚠️ админу.
        notify.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    def test_rehearsal_reminder_counts_from_its_day(self):
        reminder_id = self.reminder("спевка", days=1)
        # Суббота перед воскресеньем — не день спевки: ни отправки, ни ⚠️.
        bot, load, notify = self.process(
            reminder_id, date(2026, 10, 31), {"звук": ["Василий"]}
        )
        notify.assert_not_awaited()
        bot.send_message.assert_not_awaited()
        # Вторник — за день до среды спевки.
        bot, load, notify = self.process(
            reminder_id, date(2026, 10, 27), {"спевка": ["Елисей"]}
        )
        self.assertEqual(load.await_args.kwargs["only_date"], WEDNESDAY)
        notify.assert_not_awaited()
        bot.send_message.assert_awaited()


    def test_task_reminder_on_one_off_day(self):
        """Ревью greptile к PR #88: спевка разово в воскресенье (день на
        одну неделю) — напоминание задачи приходит и в этот день."""
        reminder_id = self.reminder("спевка", days=1)
        bot, load, notify = self.process(
            reminder_id, date(2026, 10, 31),
            {"звук": ["Василий"], "спевка": ["Елисей"]},
        )
        self.assertEqual(load.await_args.kwargs["only_date"], SUNDAY)
        notify.assert_not_awaited()
        bot.send_message.assert_awaited()
        # Общее напоминание в среду по-прежнему не приходит.
        common = self.reminder(None)
        bot, load, _ = self.process(common, WEDNESDAY, {"спевка": ["Елисей"]})
        load.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    def test_one_off_day_period_and_load_failure(self):
        """Разовый день — период по воскресенью его недели; сбой загрузки
        в чужой день не шлёт админу сообщение каждый день."""
        from bot import app

        reminder_id = self.reminder("спевка")
        self.registry.set_group_reminder_period(
            SUPER, reminder_id, SUNDAY, None, today=date(2026, 10, 20),
        )
        # Пятница 30.10 — неделя 01.11, в периоде.
        bot, load, _ = self.process(
            reminder_id, date(2026, 10, 30), {"спевка": ["Елисей"]},
        )
        bot.send_message.assert_awaited()
        # Понедельник 02.11 («вс +1») — неделя 01.11; при «по 01.11» тоже
        # в периоде.
        self.registry.set_group_reminder_period(
            SUPER, reminder_id, None, SUNDAY, today=date(2026, 10, 20),
        )
        bot, _, _ = self.process(
            reminder_id, date(2026, 11, 2), {"спевка": ["Елисей"]},
        )
        bot.send_message.assert_awaited()
        logger = MagicMock()

        async def failing():
            with patch.object(
                app, "_load_service_task_assignments",
                new=AsyncMock(side_effect=OSError("disk")),
            ), patch.object(
                app, "_notify_admin", new=AsyncMock(return_value=True)
            ) as notify:
                await app._process_service_reminder(
                    SimpleNamespace(send_message=AsyncMock()),
                    SimpleNamespace(admin_tg_id=SUPER), self.tmp, TZ,
                    self.registry, "sound", reminder_id, logger, logger,
                    run_date=date(2026, 11, 6),
                    state_cache=SimpleNamespace(state={}, save=MagicMock()),
                )
            return notify

        asyncio.run(failing()).assert_not_awaited()

if __name__ == "__main__":
    unittest.main()

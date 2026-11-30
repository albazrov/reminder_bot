"""Решение 17, шаг 5а: напоминание служения считается от воскресенья,
напоминание задачи — от дня своей задачи (спевка — вс −4, среда)."""
import asyncio
import hashlib
import tempfile
import unittest
from datetime import date, datetime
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

    def tearDown(self):
        self._tmp.cleanup()

    def reminder(self, task: str | None, days: int = 0) -> int:
        reminder_id = self.registry.add_group_reminder(
            SUPER, "sound", days, "10:00", f"Текст {task}",
            allow_duplicate=True,
        )
        if task:
            self.registry.set_group_reminder_task(SUPER, reminder_id, task)
        return reminder_id

    def process(self, reminder_id: int, run_date: date, assignments: dict):
        from bot import app

        bot = SimpleNamespace(send_message=AsyncMock())
        logger = MagicMock()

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
            ):
                await app._process_service_reminder(
                    bot, SimpleNamespace(admin_tg_id=SUPER), self.tmp, TZ,
                    self.registry, "sound", reminder_id, logger, logger,
                    run_date=run_date,
                    state_cache=SimpleNamespace(state={}, save=MagicMock()),
                )
            return load, notify

        load, notify = asyncio.run(run())
        return bot, load, notify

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
                datetime(2026, 11, 2, 9, 0, tzinfo=TZ),
                self.registry.get_group_reminder(reminder_id),
                self.registry, "sound",
            ),
            (date(2026, 11, 2), date(2026, 11, 2), date(2026, 11, 1)),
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
        self.assertIn("Анна — 27.10 (вт)", preview_text)
        self.assertIn("Борис — 29.10 (чт) – 02.11 (пн)", preview_text)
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
                first_day = date(2026, 10, 28)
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
                for day in (date(2026, 10, 28), date(2026, 10, 28), date(2026, 10, 31)):
                    await app._process_service_reminder(
                        bot, credentials, self.tmp, TZ,
                        self.registry, "sound", reminder_id, logger, logger,
                        run_date=day,
                    )
                bot.send_message.assert_awaited()
                self.assertEqual(bot.send_message.await_count, 2)
                group_text = bot.send_message.await_args_list[0].args[1]
                report_text = plain_text(bot.send_message.await_args_list[1].args[1])
                self.assertIn(">Анна</a> — 27.10 (вт)", group_text)
                self.assertIn(">Борис</a> — 29.10 (чт) – 02.11 (пн)", group_text)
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
            text.splitlines(), ["• B — 29.10 (чт)", "• B — 29.10 (чт) – 02.11 (пн)"],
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
        self.assertTrue(text.endswith(" — 27.10 (вт)"), text)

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

import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from bot.personal_reminders import (
    personal_reminder_block_reason,
    personal_reminder_forecast,
    personal_rule_label,
)
from bot.scheduler import reminder_send_datetime
from bot.service_registry import ServiceRegistry


class PersonalReminderForecastTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.registry = ServiceRegistry(Path(self.tmp.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -10055, enabled=True)
        self.now = datetime(2026, 11, 10, 12, tzinfo=ZoneInfo("Europe/Moscow"))
        self.month = date(2026, 11, 1)

    def rule(self, name="Алексей", person=2001, task="Микшер", **kwargs):
        self.registry.set_responsible_contact(1001, "sound", task, name, person)
        self.registry.set_user_notifications_enabled(person, "sound", True)
        text_id = self.registry.ensure_user_text(person, "sound", task)
        return self.registry.add_schedule(
            text_id, kwargs.pop("days", 1), kwargs.pop("clock", "18:00"), **kwargs,
        )

    def approve(self, slots, *, month="2026-11", tasks=None):
        self.registry.save_schedule_draft(
            "sound", month, run_id=None, dates=list(slots),
            tasks=tasks or [{"name": "Микшер", "needed": 1}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", month, slots, chat_id=None, message_id=None,
        )

    def forecast(self):
        return "\n\n".join(personal_reminder_forecast(
            self.registry, 1001, "sound", self.month, self.now,
        ))

    def test_forecast_task_order_preserves_dates_rules_and_database(self):
        self.rule(task="сборка")
        self.rule(task="звук")
        text_id = self.registry.ensure_user_text(2001, "sound", "звук")
        self.registry.add_schedule(text_id, 0, "09:00", origin="user")
        tasks = [{"name": task, "needed": 1} for task in ("сборка", "звук")]
        for assigned in (True, False):
            with self.subTest(assigned=assigned):
                self.approve({
                    day: {task["name"]: ["Алексей"] if assigned else []
                          for task in tasks}
                    for day in ("2026-11-15", "2026-11-22")
                }, tasks=tasks)
                schedules = self.registry.list_service_user_reminder_schedules(
                    1001, "sound",
                )
                original_ids = [rule["schedule_id"] for rule in schedules]
                with self.registry._connection() as connection:
                    before = "\n".join(connection.iterdump())
                with patch.object(
                    self.registry, "list_service_user_reminder_schedules",
                    return_value=schedules,
                ):
                    entries = personal_reminder_forecast(
                        self.registry, 1001, "sound", self.month, self.now,
                    )
                if assigned:
                    self.assertEqual(
                        [entry.splitlines()[0] for entry in entries],
                        [
                            f"📅 {day} · {task} · Алексей"
                            for day in ("15.11.2026", "22.11.2026")
                            for task in ("звук", "звук", "сборка")
                        ],
                    )
                else:
                    self.assertEqual(
                        [entry.splitlines()[0] for entry in entries[1:]],
                        ["• Алексей · звук", "• Алексей · звук",
                         "• Алексей · сборка"],
                    )
                rule_lines = [entry.splitlines()[1] for entry in entries
                              if entry.startswith(("📅", "•"))]
                expected_rules = [
                    "за 1 день в 18:00", "в день служения в 09:00",
                    "за 1 день в 18:00",
                ] * (2 if assigned else 1)
                for line, expected in zip(rule_lines, expected_rules, strict=True):
                    self.assertIn(expected, line)
                self.assertEqual(
                    [rule["schedule_id"] for rule in schedules], original_ids,
                )
                with self.registry._connection() as connection:
                    self.assertEqual("\n".join(connection.iterdump()), before)

    def test_exact_dates_timezone_and_past_time(self):
        self.rule()
        self.approve({
            "2026-11-08": {"Микшер": ["Алексей"]},
            "2026-11-15": {"Микшер": ["Алексей"]},
        })
        text = self.forecast()
        self.assertIn("14.11.2026 18:00 — запланировано", text)
        self.assertIn(
            "07.11.2026 18:00 — время прошло, отправка не зафиксирована", text,
        )
        self.assertEqual(
            reminder_send_datetime(date(2026, 11, 15), 1, "18:00", self.now.tzinfo),
            datetime(2026, 11, 14, 18, tzinfo=self.now.tzinfo),
        )

    def test_send_date_outside_selected_month_and_year(self):
        self.rule(days=6)
        self.month = date(2027, 1, 1)
        self.now = datetime(2026, 12, 1, tzinfo=self.now.tzinfo)
        self.approve({"2027-01-03": {"Микшер": ["Алексей"]}}, month="2027-01")
        self.assertIn("28.12.2026 18:00 — запланировано", self.forecast())

    def test_own_day_from_adjacent_plan_is_included_by_actual_date(self):
        self.rule()
        self.approve(
            {"2026-12-06": {"Микшер": ["Алексей"]}}, month="2026-12",
            tasks=[{"name": "Микшер", "needed": 1, "day": -6}],
        )
        text = self.forecast()
        self.assertIn("30.11.2026 · Микшер · Алексей", text)
        self.assertIn("29.11.2026 18:00 — запланировано", text)
        self.assertNotIn("06.12.2026 ·", text)
        self.assertIn("График выбранного месяца не утверждён", text)

    def test_disabled_notifications_and_disabled_rule(self):
        first = self.rule()
        self.rule("Мария", 3001, enabled=False)
        self.registry.set_user_notifications_enabled(2001, "sound", False)
        self.approve({"2026-11-15": {"Микшер": ["Алексей", "Мария"]}})
        text = self.forecast()
        self.assertIn("уведомления выключены", text)
        self.assertIn("правило выключено", text)
        listed = self.registry.list_service_user_reminder_schedules(1001, "sound")
        self.assertEqual(len(listed), 2)
        self.assertEqual(listed[0]["schedule_id"], first["id"])

    def test_delivery_and_answers(self):
        rule = self.rule()
        for answer, expected in ((None, "уже отправлено"), ("confirmed", "принял"),
                                 ("declined", "отказался")):
            with self.subTest(answer=answer):
                self.approve({"2026-11-15": {"Микшер": ["Алексей"]}})
                self.registry.mark_user_reminder_delivered(rule["id"], "2026-11-15")
                if answer:
                    self.registry.set_confirmation(
                        "sound", "2026-11-15", "Микшер", 2001, answer,
                    )
                self.assertIn(f"18:00 — {expected}", self.forecast())

    def test_multiple_rules_and_no_assignment(self):
        self.rule()
        self.rule("Мария", 3001)
        text_id = self.registry.ensure_user_text(2001, "sound", "Микшер")
        self.registry.add_schedule(text_id, 0, "09:00", origin="user")
        self.approve({"2026-11-15": {"Микшер": ["Алексей"]}})
        text = self.forecast()
        self.assertIn("14.11.2026 18:00", text)
        self.assertIn("15.11.2026 09:00", text)
        self.assertIn("Правило: своё, в день служения", text)
        self.assertIn("Мария · Микшер", text)
        self.assertIn("нет назначения", text)

    def test_no_binding_and_no_rules(self):
        self.registry.set_responsible_contact(
            1001, "sound", "Микшер", "Мария", 3001,
        )
        self.registry.set_user_notifications_enabled(3001, "sound", True)
        self.approve({"2026-11-15": {"Микшер": ["Алексей", "Мария"]}})
        text = self.forecast()
        self.assertIn("Алексей\nНе отправляется: нет привязки Telegram", text)
        self.assertIn("Мария\nНе отправляется: нет включённого правила", text)

    def test_assigned_regular_namesake_keeps_forecast_and_delivery_alongside_one_off(self):
        from bot import schedule_editor, schedule_plan
        from bot.app import _process_user_reminder_schedule

        reg = self.registry
        reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка", "звук"])
        reg.set_user_notifications_enabled(5005, "sound", True)
        old = reg.add_schedule(reg.ensure_user_text(5005, "sound", "звук"), 1, "18:00")
        reg.set_service_member_tasks(1001, "sound", "Анна", ["сборка"])
        self.assertIsNone(reg.get_user_reminder_schedule(old["id"]))
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        reg.set_user_notifications_enabled(5007, "sound", True)
        rule = reg.add_schedule(reg.ensure_user_text(5007, "sound", "звук"), 1, "18:00")
        both, one = "2026-11-15", "2026-11-22"
        slots = {both: {"звук": ["Анна · 5005", "Анна · 5007"]}, one: {"звук": ["Анна · 5005"]}}
        reg.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=list(slots), tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots=slots, last_served={},
        )
        draft = schedule_editor.execute(reg, 1001, "sound", "2026-11", {"action": "load"})
        schedule_editor.execute(reg, 1001, "sound", "2026-11", {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        self.assertEqual(reg.one_off_contacts("sound", date.fromisoformat(both))["звук", "Анна"], {})
        with self.assertRaisesRegex(ValueError, "не привязан"):
            reg.ensure_user_text(5005, "sound", "звук")
        self.assertEqual([r["schedule_id"] for r in reg.list_enabled_user_reminder_schedules()], [rule["id"]])
        forecast = self.forecast()
        self.assertIn("14.11.2026 18:00 — запланировано", forecast)
        self.assertNotIn("21.11.2026 18:00", forecast)
        self.assertEqual(forecast.count("нет включённого правила"), 2)
        self.assertNotIn("нет назначения", forecast)
        self.assertNotIn("5005", forecast)
        self.assertNotIn("5007", forecast)
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)))
        for day in (14, 14, 21):
            asyncio.run(_process_user_reminder_schedule(
                bot, SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused"),
                Path(self.tmp.name), self.now.tzinfo, reg, rule["id"], MagicMock(), MagicMock(),
                run_date=date(2026, 11, day),
            ))
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], 5007)
        self.assertTrue(reg.is_user_reminder_delivered(rule["id"], both))
        self.assertFalse(reg.is_user_reminder_delivered(rule["id"], one))
        self.assertIn("уже отправлено", self.forecast())

    def test_answer_without_remaining_rule_is_visible(self):
        self.registry.set_responsible_contact(
            1001, "sound", "Микшер", "Мария", 3001,
        )
        self.approve({"2026-11-15": {"Микшер": ["Мария"]}})
        self.registry.set_confirmation(
            "sound", "2026-11-15", "Микшер", 3001, "confirmed",
        )
        self.assertIn("Статус: принял.", self.forecast())

    def test_approved_empty_date_is_not_treated_as_missing_approval(self):
        self.approve({"2026-11-15": {"Микшер": []}})
        text = self.forecast()
        self.assertIn("В утверждённом графике нет назначений", text)
        self.assertNotIn("не утверждён", text)

    def test_guest_replacement_does_not_inherit_unique_contacts_reminder(self):
        from bot.identity_rehearsal import prepare_test_catalog

        self.rule()
        self.rule("Мария", 3001)
        self.approve({"2026-11-15": {"Микшер": ["Алексей"]},
                      "2026-11-22": {"Микшер": ["Мария"]}})
        prepare_test_catalog(self.registry)
        self.registry.set_replacement(
            "sound", "2026-11-15", "Микшер", "Алексей", "Мария", 9909, "", "admin", 1001,
        )
        text = self.forecast()
        self.assertIn("15.11.2026 · Микшер · Мария\nНе отправляется: нет привязки Telegram к задаче.", text)
        self.assertNotIn("14.11.2026 18:00", text)
        self.assertIn("21.11.2026 18:00 — запланировано", text)

    def test_replacement_is_applied_and_former_assignee_not_predicted(self):
        self.rule()
        self.rule("Мария", 3001)
        self.approve({"2026-11-15": {"Микшер": ["Алексей"]}})
        self.registry.set_replacement(
            "sound", "2026-11-15", "Микшер", "Алексей", "Мария",
            3001, "", "admin", 1001,
        )
        text = self.forecast()
        self.assertIn("15.11.2026 · Микшер · Мария", text)
        self.assertNotIn("15.11.2026 · Микшер · Алексей", text)

    def test_empty_approved_plan_differs_from_no_approval(self):
        self.rule()
        self.assertIn("график не утверждён", self.forecast())
        self.approve({})
        text = self.forecast()
        self.assertIn("В утверждённом графике нет назначений", text)
        self.assertNotIn("график не утверждён", text)
        self.assertIn("нет назначения", text)

    def test_removed_person_key_does_not_expose_internal_telegram_id(self):
        self.approve({"2026-11-15": {"Микшер": ["Алексей · 2001"]}})
        text = self.forecast()
        self.assertIn("Алексей (нет актуальной привязки)", text)
        self.assertNotIn("2001", text)

    def test_changed_draft_does_not_replace_approved_assignments(self):
        self.rule()
        self.approve({"2026-11-15": {"Микшер": ["Алексей"]}})
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=["2026-11-15"],
            tasks=[{"name": "Микшер", "needed": 1}],
            slots={"2026-11-15": {"Микшер": ["Черновик"]}}, last_served={},
        )
        text = self.forecast()
        self.assertIn("15.11.2026 · Микшер · Алексей", text)
        self.assertNotIn("Черновик", text)

    def test_taskless_service(self):
        service_id = "books"
        task = self.registry.get_service(service_id)["name"]
        self.registry.set_group_chat(1001, service_id, -10066, enabled=True)
        self.registry.set_responsible_contact(1001, service_id, task, "Мария", 3001)
        self.registry.set_user_notifications_enabled(3001, service_id, True)
        text_id = self.registry.ensure_user_text(3001, service_id, task)
        self.registry.add_schedule(text_id, 0, "09:00")
        slots = {"2026-11-15": {task: ["Мария"]}}
        self.registry.save_schedule_draft(
            service_id, "2026-11", run_id=None, dates=list(slots),
            tasks=[{"name": task, "needed": 1, "implicit": True}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, service_id, "2026-11", slots, chat_id=None, message_id=None,
        )
        text = "\n".join(personal_reminder_forecast(
            self.registry, 1001, service_id, self.month, self.now,
        ))
        self.assertIn("Мария", text)
        self.assertIn("15.11.2026 09:00 — запланировано", text)

    def test_database_error_propagates_instead_of_empty_success(self):
        with patch.object(self.registry, "get_schedule_plan", side_effect=RuntimeError("db")):
            with self.assertRaisesRegex(RuntimeError, "db"):
                self.forecast()

    def test_admin_access_and_read_only(self):
        self.rule()
        self.approve({"2026-11-15": {"Микшер": ["Алексей"]}})
        with self.registry._connection() as connection:
            before = list(connection.iterdump())
        with patch.object(self.registry, "ensure_member_contacts") as ensure:
            self.forecast()
        ensure.assert_not_called()
        with self.registry._connection() as connection:
            self.assertEqual(before, list(connection.iterdump()))
        with self.assertRaises(PermissionError):
            personal_reminder_forecast(
                self.registry, 2001, "sound", self.month, self.now,
            )

    def test_bulk_rules_match_single_reads_including_unbound_and_disabled(self):
        self.rule("Яна", 2001)
        self.registry.set_responsible_contact(
            1001, "sound", "Микшер", "Анна", 2001,
        )
        self.rule("Мария", 3001, enabled=False)
        self.registry.set_user_notifications_enabled(3001, "sound", False)
        unbound = self.rule("Иван", 4001)
        with self.registry._connection() as connection:
            connection.execute(
                "DELETE FROM responsible_contacts WHERE telegram_id = 4001"
            )
            connection.execute(
                "DELETE FROM user_notification_prefs WHERE actor_id = 4001"
            )
        rows = self.registry.list_service_user_reminder_schedules(1001, "sound")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["name"], "Анна")
        self.assertEqual(rows[-1]["schedule_id"], unbound["id"])
        self.assertIsNone(rows[-1]["name"])
        self.assertEqual(rows, [
            self.registry.get_user_reminder_schedule(row["schedule_id"])
            for row in rows
        ])

    def test_bulk_forecast_state_is_scoped_to_service_and_dates(self):
        rule = self.rule()
        self.registry.set_confirmation(
            "sound", "2026-11-15", "Микшер", 2001, "confirmed",
        )
        self.registry.set_confirmation(
            "sound", "2026-12-01", "Микшер", 2001, "declined",
        )
        for day in ("2026-10-31", "2026-11-01", "2026-11-30", "2026-12-01"):
            self.registry.mark_user_reminder_delivered(rule["id"], day)
        task = self.registry.get_service("books")["name"]
        self.registry.set_responsible_contact(1001, "books", task, "Мария", 3001)
        self.registry.set_user_notifications_enabled(3001, "books", True)
        other_text = self.registry.ensure_user_text(3001, "books", task)
        other_rule = self.registry.add_schedule(other_text, 1, "18:00")
        self.registry.mark_user_reminder_delivered(other_rule["id"], "2026-11-15")
        self.registry.set_confirmation(
            "books", "2026-11-15", task, 3001, "declined",
        )
        state = self.registry.get_personal_reminder_forecast_state(
            1001, "sound", self.month, date(2026, 11, 30),
        )
        self.assertEqual(state, (
            {(rule["id"], "2026-11-01"), (rule["id"], "2026-11-30")},
            {("2026-11-15", "Микшер", 2001): "confirmed"},
            {2001},
        ))
        with self.assertRaises(PermissionError):
            self.registry.get_personal_reminder_forecast_state(
                3001, "sound", self.month, date(2026, 11, 30),
            )
        with self.assertRaises(ValueError):
            self.registry.get_personal_reminder_forecast_state(
                1001, "sound", date(2026, 11, 30), self.month,
            )

    def test_forecast_database_reads_do_not_grow_with_people_or_rules(self):
        days = [f"2026-11-{day:02d}" for day in (1, 8, 15, 22, 29)]
        names = []

        def measure():
            self.approve({day: {"Микшер": list(names)} for day in days})
            queries = []
            connect = self.registry._connect

            def traced_connect():
                connection = connect()
                connection.set_trace_callback(queries.append)
                return connection

            with patch.object(self.registry, "_connect", side_effect=traced_connect) as spy:
                entries = personal_reminder_forecast(
                    self.registry, 1001, "sound", self.month, self.now,
                )
            return spy.call_count, len(queries), entries

        names.append("Участник 00")
        self.rule(names[-1])
        small_connections, small_queries, _ = measure()
        for number in range(1, 70):
            names.append(f"Участник {number:02d}")
            self.rule(names[-1], 2001 + number)
        connections, queries, entries = measure()
        self.assertEqual(len(entries), 350)
        self.assertEqual(connections, small_connections)
        self.assertEqual(queries, small_queries)
        self.assertLessEqual(connections, 20)
        self.assertLessEqual(queries, 60)
        with self.registry._connection() as connection:
            connection.execute("DELETE FROM user_reminder_schedules")
        no_rule_connections, no_rule_queries, entries = measure()
        self.assertEqual(len(entries), 350)
        self.assertEqual(no_rule_connections, connections)
        self.assertEqual(no_rule_queries, queries)
        self.assertTrue(all("нет включённого правила" in entry for entry in entries))

    def test_unbound_rule_is_not_hidden(self):
        rule = self.rule()
        with self.registry._connection() as connection:
            connection.execute("DELETE FROM responsible_contacts WHERE telegram_id = 2001")
        self.approve({})
        text = self.forecast()
        self.assertIn("Получатель без привязки", text)
        self.assertIn("нет привязки Telegram", text)
        self.assertFalse(self.registry.is_user_reminder_delivered(rule["id"], "2026-11-15"))

    def test_shared_eligibility(self):
        self.rule()
        rule = self.registry.list_service_user_reminder_schedules(1001, "sound")[0]
        assignments = {"Микшер": ["Алексей"]}
        self.assertIsNone(personal_reminder_block_reason(
            rule, assignments, event_found=True, approved=True,
        ))
        for key, value, reason in (
            ("service_enabled", False, "служение выключено"),
            ("schedule_enabled", False, "правило выключено"),
            ("notifications_enabled", False, "уведомления выключены"),
            ("name", None, "нет привязки Telegram к задаче"),
        ):
            with self.subTest(key=key):
                self.assertEqual(personal_reminder_block_reason(
                    {**rule, key: value}, assignments, event_found=True, approved=True,
                ), reason)
        self.assertEqual(personal_reminder_block_reason(
            rule, {"Микшер": {"names": ["Алексей"], "is_informational": True}},
            event_found=True, approved=True,
        ), "информационная задача — без личных уведомлений")

    def test_rule_wording(self):
        for days, words in ((0, "в день служения"), (1, "за 1 день"),
                            (2, "за 2 дня"), (6, "за 6 дней")):
            self.assertEqual(personal_rule_label(days, "09:00"), f"{words} в 09:00")

    def test_short_name_is_display_only_in_forecast_and_real_delivery(self):
        from bot.app import _process_user_reminder_schedule
        from bot.ui import plain_text

        async def run():
            rule = self.rule(name="Алексей Полный")
            self.approve({"2026-11-15": {"Микшер": ["Алексей Полный"]}})
            self.registry.set_service_member_short_name(
                1001, "sound", "Алексей Полный", "Лёша",
            )
            text = self.forecast()
            self.assertIn("Микшер · Лёша", text)
            self.assertIn("запланировано", text)
            schedule = self.registry.get_user_reminder_schedule(rule["id"])
            self.assertEqual(schedule["name"], "Алексей Полный")
            self.assertEqual(schedule["actor_id"], 2001)
            bot = SimpleNamespace(send_message=AsyncMock())
            await _process_user_reminder_schedule(
                bot, SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused"),
                Path(self.tmp.name), self.now.tzinfo, self.registry, rule["id"],
                MagicMock(), MagicMock(), run_date=date(2026, 11, 14),
            )
            body = plain_text(bot.send_message.await_args.args[1])
            self.assertIn("Лёша", body)
            self.assertNotIn("Алексей Полный", body)
            self.assertTrue(self.registry.is_user_reminder_delivered(rule["id"], "2026-11-15"))
            self.registry.set_service_member_short_name(1001, "sound", "Алексей Полный", "")
            self.assertIn("Микшер · Алексей Полный", self.forecast())

        asyncio.run(run())

    def test_forecast_matches_delivery_on_same_fixtures(self):
        from bot.app import _process_user_reminder_schedule

        async def run():
            rule = self.rule()
            self.approve({"2026-11-15": {"Микшер": ["Алексей"]}})
            for scenario in ("disabled", "answered", "delivered", "scheduled"):
                with self.subTest(scenario=scenario):
                    self.registry.set_user_notifications_enabled(
                        2001, "sound", scenario != "disabled",
                    )
                    with self.registry._connection() as connection:
                        connection.execute("DELETE FROM service_confirmations")
                        connection.execute("DELETE FROM user_reminder_deliveries")
                    if scenario == "answered":
                        self.registry.set_confirmation(
                            "sound", "2026-11-15", "Микшер", 2001, "confirmed",
                        )
                    if scenario == "delivered":
                        self.registry.mark_user_reminder_delivered(
                            rule["id"], "2026-11-15",
                        )
                    with patch("bot.app._download_schedule", new=AsyncMock()) as download:
                        text = self.forecast()
                        self.assertEqual(
                            "— запланировано" in text, scenario == "scheduled",
                        )
                        bot = SimpleNamespace(send_message=AsyncMock())
                        await _process_user_reminder_schedule(
                            bot,
                            SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused"),
                            Path(self.tmp.name), self.now.tzinfo, self.registry,
                            rule["id"], MagicMock(), MagicMock(),
                            run_date=date(2026, 11, 14),
                        )
                        self.assertEqual(
                            bot.send_message.await_count, int(scenario == "scheduled"),
                        )
                        download.assert_not_awaited()

        asyncio.run(run())

    def test_delivery_survives_ambiguous_range_source_weeks(self):
        from bot.app import _process_user_reminder_schedule
        from bot.ui import plain_text

        async def run():
            rule = self.rule(task="Микшер", days=1)
            for sunday, window in (
                ("2026-11-29", [1, 2]),
                ("2026-12-06", [-6, -5]),
            ):
                month = sunday[:7]
                slots = {sunday: {"Микшер": ["Алексей"]}}
                self.registry.save_schedule_draft(
                    "sound", month, run_id=None, dates=[sunday],
                    tasks=[{
                        "name": "Микшер", "needed": 1, "max": 1,
                        "window": window, "default_day": window[0],
                    }],
                    slots=slots, last_served={},
                )
                self.registry.approve_schedule_plan(
                    1001, "sound", month, slots,
                    chat_id=None, message_id=None,
                    approved_slot_days={
                        sunday: {"Микшер": {"Алексей": window[0]}},
                    },
                )
            bot = SimpleNamespace(send_message=AsyncMock())
            await _process_user_reminder_schedule(
                bot,
                SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused"),
                Path(self.tmp.name), self.now.tzinfo, self.registry, rule["id"],
                MagicMock(), MagicMock(), run_date=date(2026, 11, 29),
            )

            self.assertTrue(
                self.registry.is_user_reminder_delivered(
                    rule["id"], "2026-11-30",
                )
            )
            self.assertIn(
                "30.11.2026",
                plain_text(bot.send_message.await_args.args[1]),
            )

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

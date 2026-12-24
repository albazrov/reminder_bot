"""Этап 3.2: ответы на личные напоминания и отчёт админам служения."""
import asyncio
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from bot import schedule_plan
from bot.admin_report import (
    build_report_text,
    fit_one_screen,
    refresh_admin_reports,
    send_admin_reports,
)
from bot.handlers import register
from bot.notifier import build_personal_answer_kb
from bot.service_registry import ServiceRegistry, task_token
from bot.ui import render_screen_chunks

SUPER = 67890
ADMIN = 12345
MEMBER = 4004
FUTURE = date(2099, 1, 4)
ASSIGNMENTS = {"звук": {"names": ["Алексей"]}, "сборка": {"names": ["Борис"]}}


class RegistryTestCase(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.registry = ServiceRegistry(Path(temp_dir.name) / "r.sqlite3")
        self.registry.initialize(SUPER, -100)
        self.registry.set_responsible_contact(
            SUPER, "sound", "звук", "Алексей", MEMBER, "@alex"
        )


class ConfirmationRegistryTest(RegistryTestCase):
    def test_existing_reports_survive_source_week_migration(self):
        iso = FUTURE.isoformat()
        self.registry.save_admin_report("sound", iso, SUPER, 5, ASSIGNMENTS)
        with self.registry._connection() as connection:
            connection.execute("ALTER TABLE admin_report_messages DROP COLUMN source_sunday")
        self.registry.initialize(SUPER, -100)
        self.assertEqual(self.registry.list_admin_reports("sound", iso), [
            {"admin_id": SUPER, "message_id": 5, "assignments": ASSIGNMENTS},
        ])
        self.registry.save_admin_report(
            "sound", iso, SUPER, 5, ASSIGNMENTS, source_sunday="2026-11-01",
        )
        self.assertEqual(
            self.registry.list_admin_reports("sound", iso)[0]["source_sunday"],
            "2026-11-01",
        )

    def test_answer_is_stored_and_change_detected(self):
        iso = FUTURE.isoformat()
        self.assertEqual(
            self.registry.set_confirmation("sound", iso, "звук", MEMBER, "confirmed"),
            ("Алексей", True),
        )
        self.assertEqual(
            self.registry.set_confirmation("sound", iso, "звук", MEMBER, "confirmed"),
            ("Алексей", False),
        )
        self.registry.set_confirmation("sound", iso, "звук", MEMBER, "declined")
        self.assertEqual(
            self.registry.get_confirmation("sound", iso, "звук", MEMBER), "declined"
        )
        self.assertEqual(
            self.registry.list_confirmations("sound", iso),
            {("звук", MEMBER): "declined"},
        )

    def test_only_linked_person_can_answer(self):
        with self.assertRaises(PermissionError):
            self.registry.set_confirmation(
                "sound", FUTURE.isoformat(), "сборка", MEMBER, "confirmed"
            )

    def test_task_token_resolves_only_linked_tasks(self):
        self.assertEqual(
            self.registry.linked_task_by_token("sound", MEMBER, task_token("звук")),
            "звук",
        )
        self.assertIsNone(
            self.registry.linked_task_by_token("sound", MEMBER, task_token("сборка"))
        )
        self.assertIsNone(
            self.registry.linked_task_by_token("sound", 5555, task_token("звук"))
        )

    def test_report_template_validation(self):
        with self.assertRaises(ValueError):
            self.registry.set_admin_report_template(SUPER, "sound", "{unknown}")
        self.registry.set_admin_report_template(SUPER, "sound", "{service_name}")
        self.assertEqual(
            self.registry.get_service("sound")["admin_report_template"],
            "{service_name}",
        )
        self.registry.set_admin_report_template(SUPER, "sound", None)
        self.assertIsNone(self.registry.get_service("sound")["admin_report_template"])


class ReportTextTest(unittest.TestCase):
    def test_default_report_lists_delivery_and_answers(self):
        text = build_report_text(
            None, "Звук", FUTURE, ASSIGNMENTS,
            {("звук", "Алексей"): {"telegram_id": MEMBER}},
            lambda telegram_id: True,
            {("звук", MEMBER): "confirmed"},
        )
        self.assertIn("📋 Отчёт · Звук · 04.01.2099", text)
        self.assertIn("✅ Алексей (звук) — уведомления включены", text)
        self.assertIn("⚪ Борис (сборка) — тг аккаунт к боту не подключен", text)
        self.assertNotIn("⚪ Борис (сборка) — не привязан", text)
        self.assertIn("✅ подтвердил(а) — Алексей (звук)", text)
        self.assertIn("⏳ нет ответа — Борис (сборка)", text)

    def test_senior_precedes_shift_in_admin_report(self):
        assignments = {
            "в смене": {"names": ["Алексей"]},
            "старший": {"names": ["Борис"]},
        }
        text = build_report_text(
            None,
            "Орг. команда",
            FUTURE,
            assignments,
            {},
            lambda telegram_id: True,
            {},
        )

        self.assertLess(text.index("⭐ старший"), text.index("👥 в смене"))
        self.assertLess(
            text.index("Борис (старший)"),
            text.index("Алексей (в смене)"),
        )

    def test_custom_template_and_muted_person(self):
        text = build_report_text(
            "{service_name}: {confirmation_status} | {delivery_status}",
            "Звук", FUTURE, {"звук": {"names": ["Алексей"]}},
            {("звук", "Алексей"): {"telegram_id": MEMBER}},
            lambda telegram_id: False,
            {("звук", MEMBER): "declined"},
        )
        self.assertEqual(
            text,
            "Звук: 🚫 не сможет — Алексей (звук) | "
            "🔕 Алексей (звук) — уведомления выключены",
        )


class ReportAnswersTest(RegistryTestCase):
    def _approve_namesakes(self, actual, slots, days, window=None):
        from bot import schedule_editor

        reg = self.registry
        reg.set_group_chat(SUPER, "sound", -1005555, enabled=True)
        reg.bind_service_member(SUPER, "sound", "Анна", 5005, tasks=["сборка"])
        with reg._connection() as db:
            reg._write_contact(db, SUPER, "sound", "звук", "Анна", 5007, "")
        reg.set_user_notifications_enabled(5005, "sound", False)
        reg.set_user_notifications_enabled(5007, "sound", True)
        task = {"name": "звук", "needed": 1, "max": 2}
        if window:
            task.update(window=window, default_day=0)
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=list(slots), tasks=[task],
            slots=slots, days=days, last_served={},
        )
        draft = schedule_editor.execute(reg, SUPER, "sound", "2027-01", {"action": "load"})
        schedule_editor.execute(reg, SUPER, "sound", "2027-01", {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        reg.set_confirmation("sound", actual, "звук", 5007, "confirmed")

    def _check_namesake_answers(self, *, ranged=False, fixed=False):
        from bot.admin_report import report_text

        reg = self.registry
        day = "2027-01-03"
        self._approve_namesakes(
            day, {day: {"звук": ["Анна · 5005", "Анна · 5007"]}},
            {day: {"Анна · 5007": 0}} if fixed else {}, window=[0, 1] if ranged else None,
        )
        assignments = {"звук": ["Анна"]}
        text = report_text(
            reg, reg.get_service("sound"), date.fromisoformat(day),
            {day: assignments} if ranged else assignments, SUPER, 4096,
            source_sunday=day if ranged else None,
        )
        self.assertNotIn("LINK:", text)
        self.assertNotRegex(text, "5005|5007|аккаунт к боту не подключен")
        self.assertEqual(text.count("уведомления включены"), 1)
        self.assertEqual(text.count("уведомления выключены"), 1)
        self.assertEqual(text.count("подтвердил(а)"), 1)
        self.assertEqual(text.count("нет ответа"), 1)
        if fixed:
            self.assertIn("📅 03.01 (вс)\n✅ подтвердил(а)", text)
            self.assertIn("📆 03.01 (вс) – 04.01 (пн)\n⏳ нет ответа", text)
        else:
            self.assertIn("Анна (1) (звук) — уведомления выключены", text)
            self.assertIn("подтвердил(а) — Анна (2) (звук)", text)

    def test_report_lists_one_off_and_regular_namesake_answers_separately(self):
        self._check_namesake_answers()

    def test_range_report_lists_one_off_and_regular_namesake_answers_separately(self):
        self._check_namesake_answers(ranged=True)

    def test_range_report_keeps_namesake_answers_under_their_own_periods(self):
        self._check_namesake_answers(ranged=True, fixed=True)

    def test_range_report_only_counts_namesakes_from_its_own_week(self):
        from bot.admin_report import report_text

        reg = self.registry
        first, second, actual = "2027-01-03", "2027-01-10", "2027-01-05"
        self._approve_namesakes(
            actual, {first: {"звук": ["Анна · 5005"]}, second: {"звук": ["Анна · 5007"]}},
            {first: {"Анна · 5005": 2}, second: {"Анна · 5007": -5}}, window=[-5, 2],
        )
        for day in (first, second):
            text = report_text(
                reg, reg.get_service("sound"), date.fromisoformat(day),
                {actual: {"звук": ["Анна"]}}, SUPER, 4096, source_sunday=day,
            )
            self.assertNotIn("LINK:", text)
            self.assertEqual(text.count("подтвердил(а)"), int(day == second))
            self.assertEqual(text.count("нет ответа"), int(day == first))

    def test_range_report_resolves_one_off_contacts_per_actual_day(self):
        from bot.admin_report import report_text

        first, second = date(2026, 10, 29), date(2026, 10, 30)
        assignments = {day.isoformat(): {"звук": ["Алексей"]} for day in (first, second)}
        for day in (first, second):
            self.registry.set_confirmation("sound", day.isoformat(), "звук", MEMBER, "confirmed")
        roles = {(day, "Алексей"): (True,) for day in (first, second)}
        with (
            patch.object(schedule_plan, "approved_range_week", return_value=((-3, 1), "звук", {})),
            patch.object(schedule_plan, "range_assignment_roles", return_value=roles),
            patch.object(self.registry, "one_off_recipients", side_effect=[
                {("звук", "Алексей"): [{"telegram_id": 7007}]}, {},
            ]),
        ):
            text = report_text(
                self.registry, self.registry.get_service("sound"), date(2026, 11, 1),
                assignments, SUPER, 4096, source_sunday="2026-11-01",
            )
        self.assertIn("LINK:7007:", text)
        self.assertIn(f"LINK:{MEMBER}:", text)
        self.assertIn("📅 29.10 (чт)\n⏳ нет ответа", text)
        self.assertIn("📅 30.10 (пт)\n✅ подтвердил(а)", text)

    def test_rebinding_name_does_not_inherit_old_answer(self):
        iso = FUTURE.isoformat()
        self.registry.set_confirmation("sound", iso, "звук", MEMBER, "confirmed")
        self.registry.set_responsible_contact(
            SUPER, "sound", "звук", "Алексей", 7007, "@other"
        )
        text = build_report_text(
            None, "Звук", FUTURE, {"звук": {"names": ["Алексей"]}},
            {("звук", "Алексей"): {"telegram_id": 7007}},
            lambda telegram_id: True,
            self.registry.list_confirmations("sound", iso),
        )
        self.assertIn("⏳ нет ответа — Алексей (звук)", text)

    def test_long_report_keeps_answers_visible(self):
        names = [f"Участник с длинным именем {index}" for index in range(300)]
        text = build_report_text(
            None, "Звук", FUTURE, {"звук": {"names": names}},
            {("звук", names[-1]): {"telegram_id": MEMBER}},
            lambda telegram_id: True,
            {("звук", MEMBER): "confirmed"},
            limit=4096,
        )
        self.assertEqual(len(render_screen_chunks(text, limit=4096)), 1)
        self.assertIn("✅ Подтверждения:", text)
        self.assertIn("сокращено", text)


class FitOneScreenTest(unittest.TestCase):
    def test_long_report_is_cut_to_one_screen(self):
        text = "\n".join(f"Строка {index}" for index in range(2000))
        fitted = fit_one_screen(text, 4096)
        self.assertEqual(len(render_screen_chunks(fitted, limit=4096)), 1)
        self.assertTrue(fitted.startswith("Строка 0"))
        self.assertIn("отчёт сокращён", fitted)
        self.assertEqual(fit_one_screen("Коротко", 4096), "Коротко")


class ReportDeliveryTest(RegistryTestCase):
    def _approve_report_day(self, names):
        sunday = FUTURE.isoformat()
        slots = {sunday: {"звук": names}}
        self.registry.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "day": 0}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
        )

    def test_initial_delivery_rechecks_approval_after_lock_wait(self):
        from bot.admin_report import _REPORT_LOCKS

        day = FUTURE.isoformat()
        key = str(self.registry.path.resolve()), "sound", day
        note = {"names": ["нет"], "is_informational": True}

        async def run(approved, after):
            if approved:
                self._approve_report_day(["Алексей"])
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)), edit_message_text=AsyncMock(),
            )
            lock = _REPORT_LOCKS[key] = asyncio.Lock()
            async with lock:
                delivery = asyncio.create_task(send_admin_reports(
                    bot, self.registry, self.registry.get_service("sound"), FUTURE,
                    {"звук": {"names": ["Алексей"]}, "2я часть": note}, SUPER, MagicMock(), 4096,
                ))
                await asyncio.sleep(0)
                self.assertFalse(delivery.done())
                if after is None:
                    self.registry.cancel_schedule_approval("sound", day[:7])
                else:
                    self._approve_report_day(after)
            if after is None:
                self.assertFalse(await delivery)
                bot.send_message.assert_not_awaited()
                self.assertEqual(self.registry.list_admin_reports("sound", day), [])
            else:
                self.assertTrue(await delivery)
                bot.send_message.assert_awaited_once()
                text = bot.send_message.await_args.args[1]
                self.assertIn("Виктор" if after else "нет назначений", text)
                self.assertNotIn("Алексей", text)
                report, = self.registry.list_admin_reports("sound", day, include_provenance=True)
                self.assertTrue(report["approved_ordinary"])
                self.assertEqual(report["assignments"]["2я часть"], note)
                self.assertEqual(report["assignments"].get("звук", {}).get("names", []), after)
                self.registry.delete_admin_report("sound", day, SUPER)
                self.registry.cancel_schedule_approval("sound", day[:7])
            bot.edit_message_text.assert_not_awaited()

        for approved, after in ((True, None), (True, ["Виктор"]), (False, ["Виктор"]), (True, [])):
            with self.subTest(approved=approved, after=after):
                asyncio.run(run(approved, after))

    def test_rebuilt_report_uses_current_workbook_notes_without_stale_people(self):
        day = FUTURE.isoformat()
        self.registry.schedule_source_key = "current"
        self.registry.save_schedule_notes("other", "1", [["sound", day, "другой файл", "нет"]])
        self.registry.save_schedule_notes("current", "2", [
            ["sound", day, "2я часть", "да"], ["sound", day, "звук", "не участник"],
            ["assembly", day, "другое служение", "нет"], ["sound", "2099-01-05", "другая дата", "нет"],
        ])
        self.registry.save_admin_report("sound", day, SUPER, 5, {
            **ASSIGNMENTS, "2я часть": {"names": ["нет"], "is_informational": True},
        })
        self._approve_report_day(["Виктор"])
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
        expected = {
            "звук": {"names": ["Виктор"], "is_informational": False},
            "2я часть": {"names": ["да"], "is_informational": True},
        }
        for clear in (False, True):
            if clear:
                self.registry.save_schedule_notes("current", "3", [])
                del expected["2я часть"]
            self.assertTrue(asyncio.run(refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
            )))
            saved, = self.registry.list_admin_reports("sound", day)
            self.assertEqual(saved["assignments"], expected)
            self.assertIn("Виктор", bot.edit_message_text.await_args.args[0])
            self.assertNotIn("2я часть", bot.edit_message_text.await_args.args[0])
        bot.send_message.assert_not_awaited()

    def test_group_send_cannot_replace_legacy_report_with_cancelled_or_stale_approval(self):
        from bot import app

        day = FUTURE.isoformat()
        self.registry.set_group_chat(SUPER, "sound", -20002, enabled=True)
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                self._approve_report_day(["Алексей"])
                self.registry.save_admin_report("sound", day, SUPER, 5, ASSIGNMENTS)
                reminder_id = self.registry.add_group_reminder(
                    SUPER, "sound", 0, "10:00", "{task_assignments}", allow_duplicate=True,
                )

                async def send(target, *args, **kwargs):
                    if target == -20002:
                        if cancel:
                            self.registry.cancel_schedule_approval("sound", day[:7])
                        else:
                            self._approve_report_day(["Виктор"])
                    return SimpleNamespace(message_id=7)

                bot = SimpleNamespace(send_message=AsyncMock(side_effect=send), edit_message_text=AsyncMock())
                logger = MagicMock()
                asyncio.run(app._process_service_reminder(
                    bot, SimpleNamespace(admin_tg_id=SUPER, yandex_public_url=""), self.registry.path.parent,
                    ZoneInfo("UTC"), self.registry, "sound", reminder_id, logger, logger, run_date=FUTURE,
                    state_cache=SimpleNamespace(state={}, save=MagicMock()),
                ))
                self.assertIn(-20002, [call.args[0] for call in bot.send_message.await_args_list])
                saved, = self.registry.list_admin_reports("sound", day, include_provenance=True)
                self.assertEqual(saved["message_id"], 5)
                if cancel:
                    bot.edit_message_text.assert_not_awaited()
                    self.assertFalse(saved["approved_ordinary"])
                    self.assertEqual(saved["assignments"], ASSIGNMENTS)
                else:
                    bot.edit_message_text.assert_awaited_once()
                    self.assertTrue(saved["approved_ordinary"])
                    self.assertIn("Виктор", bot.edit_message_text.await_args.args[0])
                    self.assertEqual(saved["assignments"]["звук"]["names"], ["Виктор"])
                logger.exception.assert_not_called()

    def test_report_approval_read_failure_preserves_group_delivery_and_retry(self):
        from bot import app

        self.registry.set_group_chat(SUPER, "sound", -20002, enabled=True)
        self._approve_report_day(["Алексей"])
        reminder_id = self.registry.add_group_reminder(
            SUPER, "sound", 0, "10:00", "{task_assignments}", allow_duplicate=True,
        )
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
        logger = MagicMock()

        def deliver():
            asyncio.run(app._process_service_reminder(
                bot, SimpleNamespace(admin_tg_id=SUPER, yandex_public_url=""), self.registry.path.parent,
                ZoneInfo("UTC"), self.registry, "sound", reminder_id, logger, logger, run_date=FUTURE,
                state_cache=SimpleNamespace(state={}, save=MagicMock()),
            ))

        with patch.object(app, "ordinary_report_approval", side_effect=RuntimeError("busy")):
            deliver()
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [-20002])
        self.assertEqual(self.registry.list_admin_reports("sound", FUTURE.isoformat()), [])
        logger.exception.assert_called_once()
        deliver()
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [-20002, SUPER])
        self.assertEqual(self.registry.list_admin_reports("sound", FUTURE.isoformat())[0]["message_id"], 7)

    def test_empty_template_recovers_failed_report_only_after_telegram_delivery(self):
        from bot import app
        from tests.test_max_api import mock_max

        self.registry.set_group_chat(SUPER, "sound", -20002, enabled=True)
        self._approve_report_day(["Алексей"])
        day = FUTURE.isoformat()
        logger = MagicMock()

        def deliver():
            with patch.object(app, "_notify_admin", new=AsyncMock(return_value=True)):
                asyncio.run(app._process_service_reminder(
                    bot, SimpleNamespace(admin_tg_id=SUPER, yandex_public_url=""), self.registry.path.parent,
                    ZoneInfo("UTC"), self.registry, "sound", reminder_id, logger, logger, run_date=FUTURE,
                    state_cache=SimpleNamespace(state={}, save=MagicMock()),
                ))

        for pending in (False, True):
            with self.subTest(pending=pending):
                reminder_id = self.registry.add_group_reminder(
                    SUPER, "sound", 0, "10:00", "{informational_notes}", allow_duplicate=True,
                )
                bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
                    SimpleNamespace(message_id=5), RuntimeError("network"), SimpleNamespace(message_id=7),
                ]))
                deliver()
                bot.send_message.assert_not_awaited()
                self.registry.update_group_reminder(SUPER, reminder_id, body="{task_assignments}")
                deliver()
                self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [-20002, SUPER])
                self.assertEqual(self.registry.list_admin_reports("sound", day), [])
                self.assertTrue(self.registry.is_group_reminder_delivered(reminder_id, day, "group:-20002"))

                if pending:
                    client, session, _ = mock_max()
                    self.registry.max_client = client
                    self.registry.redeem_max_link_code(
                        self.registry.issue_max_link_code(SUPER, "sound"), -9001, "Команда",
                    )
                    key = reminder_id, day, -9001
                    _, _, generation = self.registry.prepare_max_group_reminder(
                        *key, ["Accepted", "Pending"], run_date=FUTURE, ordinary_only=False, grouped_text=True,
                    )
                    self.registry.advance_max_group_reminder(*key, 0, generation=generation, complete=False)
                self.registry.update_group_reminder(SUPER, reminder_id, body="{informational_notes}")
                deliver()
                if pending:
                    session.request.assert_called_once()
                    self.assertIn("отменены", session.request.call_args.kwargs["json"]["text"])
                self.assertFalse(self.registry.pending_max_group_reminders())
                self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [-20002, SUPER, SUPER])
                report, = self.registry.list_admin_reports("sound", day)
                self.assertEqual(report["message_id"], 7)
                self.assertEqual(report["assignments"]["звук"]["names"], ["Алексей"])
                self.registry.delete_admin_report("sound", day, SUPER)

    def test_conflicting_legacy_timestamps_wait_for_known_snapshot(self):
        day = FUTURE.isoformat()
        for admin, names in ((ADMIN, ["Алексей"]), (ADMIN + 1, ["Виктор"])):
            self.registry.add_service_admin(SUPER, "sound", admin)
            self.registry.save_admin_report("sound", day, admin, admin + 1, {"звук": {"names": names}})
        with self.registry._connection() as db:
            db.execute("UPDATE admin_report_messages SET updated_at=?", ("2027-01-01T00:00:00+00:00",))
        before = self.registry.list_admin_reports("sound", day, include_updated_at=True)
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
        for _ in range(2):
            self.assertFalse(asyncio.run(refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
            )))
            bot.edit_message_text.assert_not_awaited()
            self.assertEqual(self.registry.list_admin_reports("sound", day, include_updated_at=True), before)
        self.assertTrue(asyncio.run(send_admin_reports(
            bot, self.registry, self.registry.get_service("sound"), FUTURE, ASSIGNMENTS,
            SUPER, MagicMock(), 4096,
        )))
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
        )))
        self.assertEqual([row["assignments"] for row in self.registry.list_admin_reports("sound", day)],
                         [ASSIGNMENTS, ASSIGNMENTS])
        bot.send_message.assert_not_awaited()

    def test_cancelled_approval_retires_only_successfully_edited_recipients(self):
        day = FUTURE.isoformat()
        for admin in (ADMIN, ADMIN + 1):
            self.registry.add_service_admin(SUPER, "sound", admin)
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(), send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        )

        def refresh():
            return asyncio.run(refresh_admin_reports(
                bot, ServiceRegistry(self.registry.path), "sound", FUTURE, SUPER, MagicMock(), 4096,
            ))

        for partial in (False, True):
            with self.subTest(partial=partial):
                for admin in (ADMIN, ADMIN + 1):
                    self.registry.save_admin_report("sound", day, admin, admin + 10, ASSIGNMENTS)
                self._approve_report_day(["Виктор"])
                bot.edit_message_text.side_effect = [None, RuntimeError("network") if partial else None]
                self.assertEqual(refresh(), not partial)
                self.registry.cancel_schedule_approval("sound", day[:7])
                if partial:
                    bot.edit_message_text.side_effect = RuntimeError("network")
                    self.assertFalse(refresh())
                    bot.send_message.assert_not_awaited()
                    self.registry.add_service_admin(SUPER, "sound", ADMIN + 2)
                bot.edit_message_text.reset_mock(side_effect=True)
                self.assertTrue(refresh())
                rows = self.registry.list_admin_reports("sound", day)
                if partial:
                    self.assertEqual(rows, [
                        {"admin_id": ADMIN + 1, "message_id": ADMIN + 11, "assignments": ASSIGNMENTS},
                        {"admin_id": ADMIN + 2, "message_id": 7, "assignments": ASSIGNMENTS},
                    ])
                    bot.send_message.assert_awaited_once()
                    self.assertEqual(bot.send_message.await_args.args[0], ADMIN + 2)
                    bot.edit_message_text.assert_awaited_once()
                    edited = bot.edit_message_text.await_args
                    self.assertEqual(edited.kwargs["message_id"], ADMIN + 11)
                    self.assertIn("Алексей", edited.args[0])
                    self.assertNotIn("Виктор", edited.args[0])
                else:
                    self.assertEqual(rows, [])
                    bot.edit_message_text.assert_not_awaited()
                    bot.send_message.assert_not_awaited()

    def test_direct_excel_delivery_replaces_cancelled_shared_report(self):
        day = FUTURE.isoformat()
        self.registry.save_admin_report(
            "sound", day, SUPER, 5, ASSIGNMENTS, shared_ordinary=True, approved_ordinary=True,
        )
        current = {"звук": {"names": ["Виктор"]}}
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
        self.assertTrue(asyncio.run(send_admin_reports(
            bot, self.registry, self.registry.get_service("sound"), FUTURE, current,
            SUPER, MagicMock(), 4096,
        )))
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
        )))
        self.assertEqual(self.registry.list_admin_reports("sound", day, include_provenance=True), [
            {"admin_id": SUPER, "message_id": 5, "assignments": current, "approved_ordinary": False},
        ])
        self.assertEqual(bot.edit_message_text.await_count, 2)
        for edit in bot.edit_message_text.await_args_list:
            self.assertIn("Виктор", edit.args[0])
        bot.send_message.assert_not_awaited()

    def test_partial_edits_keep_latest_snapshot_even_with_equal_clocks_and_reverts(self):
        day = FUTURE.isoformat()
        admins = (ADMIN, ADMIN + 1)
        changed = {"звук": {"names": ["Виктор"]}}
        for admin in admins:
            self.registry.add_service_admin(SUPER, "sound", admin)
        service = self.registry.get_service("sound")

        def partial_update(assignments, unavailable):
            async def edit(*args, **kwargs):
                if kwargs["chat_id"] == unavailable:
                    raise RuntimeError("network")

            bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit), send_message=AsyncMock())
            self.assertFalse(asyncio.run(send_admin_reports(
                bot, self.registry, service, FUTURE, assignments, SUPER, MagicMock(), 4096,
            )))
            bot.send_message.assert_not_awaited()

        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            for revert in (False, True):
                with self.subTest(revert=revert):
                    for admin in admins:
                        self.registry.save_admin_report("sound", day, admin, admin + 1, ASSIGNMENTS)
                    partial_update(changed, ADMIN)
                    partial = self.registry.list_admin_reports("sound", day)
                    self.assertEqual({row["admin_id"]: row["assignments"] for row in partial},
                                     {ADMIN: ASSIGNMENTS, ADMIN + 1: changed})
                    if revert:
                        partial_update(ASSIGNMENTS, ADMIN + 1)
                        partial = self.registry.list_admin_reports("sound", day)
                        self.assertEqual({row["admin_id"]: row["assignments"] for row in partial},
                                         {ADMIN: ASSIGNMENTS, ADMIN + 1: changed})
                    expected = ASSIGNMENTS if revert else changed
                    bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
                    self.assertTrue(asyncio.run(refresh_admin_reports(
                        bot, ServiceRegistry(self.registry.path), "sound", FUTURE, SUPER, MagicMock(), 4096,
                    )))
                    self.assertEqual(bot.edit_message_text.await_count, 2)
                    for call in bot.edit_message_text.await_args_list:
                        self.assertIn(expected["звук"]["names"][0], call.args[0])
                        self.assertEqual(call.kwargs["message_id"], call.kwargs["chat_id"] + 1)
                    self.assertEqual([row["assignments"] for row in self.registry.list_admin_reports("sound", day)],
                                     [expected, expected])
                    bot.send_message.assert_not_awaited()

    def test_cancelled_range_retry_never_retires_legacy_date_after_weekly_row_is_gone(self):
        from bot.replacement import _notice, deliver_replacement_notices

        sunday, day = "2027-01-03", "2027-01-04"
        slots = {sunday: {"звук": ["Виктор"]}}
        self.registry.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [1, 2], "default_day": 1}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
        )
        self.registry.save_admin_report("sound", sunday + "#range", SUPER, 7, {}, source_sunday=sunday)
        self.registry.save_admin_report("sound", day, SUPER, 5, ASSIGNMENTS, source_sunday=sunday)
        notice = _notice("sound", 0, "", "отчёт админам", recipient_role="report_refresh")
        notice["report"] = {"event_date": day, "task": "звук", "limit": 4096}
        self.registry.set_replacement(
            "sound", day, "звук", "Виктор", "Иван", 123, "", "admin", SUPER, notices=[notice],
        )
        self.registry.cancel_schedule_approval("sound", sunday[:7])
        bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=RuntimeError("network")),
                              send_message=AsyncMock())
        self.assertTrue(asyncio.run(deliver_replacement_notices(bot, self.registry, MagicMock())))
        self.assertEqual(self.registry.list_admin_reports("sound", sunday + "#range"), [])
        pending, = self.registry.pending_replacement_notices()
        reopened = ServiceRegistry(self.registry.path)
        reopened.initialize(SUPER, -100)
        bot.edit_message_text.reset_mock(side_effect=True)
        with patch("bot.service_registry._utc_now", return_value="2099-01-01T00:00:00+00:00"):
            self.assertFalse(asyncio.run(deliver_replacement_notices(bot, reopened, MagicMock())))
        bot.edit_message_text.assert_awaited_once()
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 5)
        self.assertEqual(reopened.list_admin_reports("sound", day)[0]["assignments"], ASSIGNMENTS)
        self.assertEqual(reopened.pending_replacement_notices(), [])
        self.assertEqual(pending["replacement"]["source_kind"], "range")
        bot.send_message.assert_not_awaited()

        # A pre-upgrade notice may already have lost the weekly row.
        original = pending.pop("replacement")
        original.pop("source_kind")
        with reopened._connection() as db:
            reopened._record_replacement_notices(db, [pending], replacement=original)
        bot.edit_message_text.reset_mock()
        self.assertFalse(asyncio.run(deliver_replacement_notices(bot, reopened, MagicMock())))
        bot.edit_message_text.assert_awaited_once()
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 5)
        self.assertEqual(reopened.list_admin_reports("sound", day)[0]["assignments"], ASSIGNMENTS)
        self.assertEqual(reopened.pending_replacement_notices(), [])

    def test_confirmation_waits_for_first_weekly_send_and_queue_can_time_out(self):
        sunday, day = "2027-01-03", date(2027, 1, 4)
        slots = {sunday: {"звук": ["Алексей"]}}
        self.registry.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [1, 2], "default_day": 1}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
        )

        async def run():
            started, release = asyncio.Event(), asyncio.Event()

            async def send(*args, **kwargs):
                started.set()
                await release.wait()
                return SimpleNamespace(message_id=7)

            bot = SimpleNamespace(send_message=AsyncMock(side_effect=send), edit_message_text=AsyncMock())
            delivery = asyncio.create_task(send_admin_reports(
                bot, self.registry, self.registry.get_service("sound"), date.fromisoformat(sunday),
                {day.isoformat(): {"звук": {"names": ["Алексей"]}}}, SUPER, MagicMock(), 4096,
                source_sunday=sunday,
            ))
            await asyncio.wait_for(started.wait(), 2)
            self.registry.set_confirmation("sound", day.isoformat(), "звук", MEMBER, "confirmed")
            args = bot, self.registry, "sound", day, SUPER, MagicMock(), 4096
            with patch("bot.admin_report._REPORT_OPERATION_TIMEOUT", 0.05):
                with self.assertRaises(asyncio.TimeoutError):
                    await refresh_admin_reports(*args, task="звук", queued_replacement={"source_sunday": sunday})
            refresh = asyncio.create_task(refresh_admin_reports(*args, task="звук"))
            await asyncio.sleep(0)
            self.assertFalse(refresh.done())
            release.set()
            self.assertTrue(await delivery)
            self.assertTrue(await refresh)
            bot.send_message.assert_awaited_once()
            bot.edit_message_text.assert_awaited_once()
            edited = bot.edit_message_text.await_args
            self.assertEqual(edited.kwargs["message_id"], 7)
            self.assertIn("подтвердил(а) — Алексей", edited.args[0])

        asyncio.run(run())

    def test_confirmation_waiting_for_scheduled_edit_uses_latest_date_report(self):
        day = date(2027, 1, 4)
        sunday = "2027-01-03"
        latest = {"звук": {"names": ["Алексей", "Виктор"]}}
        self.registry.save_admin_report("sound", day.isoformat(), SUPER, 5, ASSIGNMENTS)

        async def run():
            started, release = asyncio.Event(), asyncio.Event()

            async def edit(*args, **kwargs):
                started.set()
                await release.wait()

            bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit), send_message=AsyncMock())
            delivery = asyncio.create_task(send_admin_reports(
                bot, self.registry, self.registry.get_service("sound"), day, latest,
                SUPER, MagicMock(), 4096, source_sunday=sunday,
            ))
            await asyncio.wait_for(started.wait(), 2)
            self.registry.set_confirmation("sound", day.isoformat(), "звук", MEMBER, "confirmed")
            refresh = asyncio.create_task(refresh_admin_reports(
                bot, self.registry, "sound", day, SUPER, MagicMock(), 4096, task="звук",
            ))
            await asyncio.sleep(0)
            self.assertFalse(refresh.done())
            release.set()
            self.assertTrue(await delivery)
            self.assertTrue(await refresh)
            self.assertEqual(bot.edit_message_text.await_count, 2)
            edited = bot.edit_message_text.await_args
            self.assertEqual(edited.kwargs["message_id"], 5)
            self.assertIn("Виктор", edited.args[0])
            self.assertIn("подтвердил(а) — Алексей", edited.args[0])
            bot.send_message.assert_not_awaited()

        asyncio.run(run())
        saved, = self.registry.list_admin_reports("sound", day.isoformat())
        self.assertEqual(saved["assignments"], latest)
        self.assertEqual(saved["source_sunday"], sunday)

    def test_range_refresh_cannot_retire_or_clear_overlapping_legacy_date_report(self):
        sunday, day = "2027-01-03", date(2027, 1, 4)
        slots = {sunday: {"звук": ["Виктор"]}}
        self.registry.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [1, 2], "default_day": 1}],
            slots=slots, last_served={},
        )
        for legacy_source, cancel, queued in (
            (None, False, False), (None, True, False), (sunday, True, False),
            (None, False, True), (sunday, True, True),
        ):
            with self.subTest(legacy_source=legacy_source, cancel=cancel, queued=queued):
                self.registry.approve_schedule_plan(
                    SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
                )
                self.registry.save_admin_report("sound", sunday + "#range", SUPER, 7, {},
                                                source_sunday=sunday)
                self.registry.save_admin_report("sound", day.isoformat(), SUPER, 5, ASSIGNMENTS,
                                                source_sunday=legacy_source)

                async def edit(*args, **kwargs):
                    if cancel and kwargs["message_id"] == 7:
                        self.registry.cancel_schedule_approval("sound", sunday[:7])

                bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit), send_message=AsyncMock())
                self.assertTrue(asyncio.run(refresh_admin_reports(
                    bot, self.registry, "sound", day, SUPER, MagicMock(), 4096, task="звук",
                    queued_replacement={"source_sunday": sunday} if queued else None,
                )))
                self.assertEqual([call.kwargs["message_id"] for call in bot.edit_message_text.await_args_list],
                                 [7, 5])
                self.assertIn("Алексей", bot.edit_message_text.await_args.args[0])
                saved, = self.registry.list_admin_reports("sound", day.isoformat())
                self.assertEqual(saved["assignments"], ASSIGNMENTS)
                self.assertEqual(saved.get("source_sunday"), legacy_source)
                bot.send_message.assert_not_awaited()

    def test_weekly_edit_rechecks_date_report_after_reapproval_as_ordinary(self):
        sunday, day = "2027-01-03", date(2027, 1, 4)

        def approve(names, **timing):
            slots = {sunday: {"звук": names}}
            self.registry.save_schedule_draft(
                "sound", sunday[:7], run_id=None, dates=[sunday],
                tasks=[{"name": "звук", "needed": 1, "max": 1, **timing}],
                slots=slots, last_served={},
            )
            self.registry.approve_schedule_plan(
                SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
            )

        for names in (["Павел"], []):
            with self.subTest(names=names):
                approve(["Виктор"], window=[1, 2], default_day=1)
                self.registry.save_admin_report("sound", sunday + "#range", SUPER, 7, {}, source_sunday=sunday)
                self.registry.save_admin_report("sound", day.isoformat(), SUPER, 5, ASSIGNMENTS)

                async def edit(*args, **kwargs):
                    if kwargs["message_id"] == 7:
                        approve(names, day=1)

                bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit), send_message=AsyncMock())
                self.assertTrue(asyncio.run(refresh_admin_reports(
                    bot, self.registry, "sound", day, SUPER, MagicMock(), 4096, task="звук",
                )))
                self.assertEqual([call.kwargs["message_id"] for call in bot.edit_message_text.await_args_list],
                                 [7, 5])
                text = bot.edit_message_text.await_args.args[0]
                self.assertNotIn("Алексей", text)
                self.assertIn("Павел" if names else "нет назначений", text)
                self.registry.cancel_schedule_approval("sound", sunday[:7])
                bot.edit_message_text.reset_mock()
                self.assertTrue(asyncio.run(refresh_admin_reports(
                    bot, self.registry, "sound", day, SUPER, MagicMock(), 4096, task="звук",
                )))
                self.assertEqual(self.registry.list_admin_reports("sound", day.isoformat()), [])
                bot.edit_message_text.assert_not_awaited()
                bot.send_message.assert_not_awaited()

    def test_unfiltered_approved_report_retires_but_migrated_excel_rows_survive(self):
        sunday, day = "2027-01-03", date(2027, 1, 4)
        slots = {sunday: {"звук": ["Алексей"]}}
        self.registry.save_schedule_draft(
            "sound", sunday[:7], run_id=None, dates=[sunday],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "day": 1}],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
        )
        bot = SimpleNamespace(edit_message_text=AsyncMock(),
                              send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
        self.assertTrue(asyncio.run(send_admin_reports(
            bot, self.registry, self.registry.get_service("sound"), day,
            {"звук": {"names": ["Алексей"]}}, SUPER, MagicMock(), 4096,
        )))
        saved, = self.registry.list_admin_reports("sound", day.isoformat())
        self.assertNotIn("source_sunday", saved)
        self.assertNotIn("shared_ordinary", saved)
        self.registry.cancel_schedule_approval("sound", sunday[:7])
        reopened = ServiceRegistry(self.registry.path)
        reopened.initialize(SUPER, -100)

        def retry():
            return asyncio.run(refresh_admin_reports(
                bot, reopened, "sound", day, SUPER, MagicMock(), 4096, task="звук",
                queued_replacement={"source_sunday": sunday, "source_kind": "ordinary"},
            ))

        self.assertTrue(retry())
        self.assertEqual(reopened.list_admin_reports("sound", day.isoformat()), [])
        bot.edit_message_text.assert_not_awaited()
        for legacy_source in (None, sunday):
            with self.subTest(legacy_source=legacy_source):
                reopened.save_admin_report("sound", day.isoformat(), SUPER, 5, ASSIGNMENTS,
                                           source_sunday=legacy_source)
                with reopened._connection() as db:
                    db.execute("ALTER TABLE admin_report_messages DROP COLUMN approved_ordinary")
                reopened.initialize(SUPER, -100)
                reopened.initialize(SUPER, -100)
                self.assertTrue(retry())
                self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 5)
                self.assertEqual(reopened.list_admin_reports("sound", day.isoformat())[0]["assignments"],
                                 ASSIGNMENTS)
        # A later approval replaces the migrated Excel snapshot only after
        # its edit succeeds, even when the previous row had a Sunday filter.
        reopened.approve_schedule_plan(SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None)
        bot.edit_message_text.side_effect = RuntimeError("network")
        self.assertFalse(retry())
        self.assertFalse(reopened.list_admin_reports(
            "sound", day.isoformat(), include_provenance=True,
        )[0]["approved_ordinary"])
        bot.edit_message_text.side_effect = None
        self.assertTrue(retry())
        updated, = reopened.list_admin_reports("sound", day.isoformat(), include_provenance=True)
        self.assertTrue(updated["approved_ordinary"])
        self.assertEqual(updated["message_id"], 5)
        self.assertNotIn("сборка", updated["assignments"])
        bot.send_message.assert_awaited_once()

    def test_date_report_follows_current_source_week_across_months(self):
        day = date(2027, 2, 1)
        old, new = "2027-01-31", "2027-02-07"
        self.registry.save_admin_report(
            "sound", day.isoformat(), SUPER, 5, ASSIGNMENTS, source_sunday=old,
        )
        for sunday, offset, name in ((old, 1, "Алексей"), (new, -6, "Борис")):
            slots = {sunday: {"звук": [name]}}
            self.registry.save_schedule_draft(
                "sound", sunday[:7], run_id=None, dates=[sunday],
                tasks=[{"name": "звук", "needed": 1, "max": 1, "day": offset}],
                slots=slots, last_served={},
            )
            self.registry.approve_schedule_plan(
                SUPER, "sound", sunday[:7], slots, chat_id=None, message_id=None,
            )
        bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())

        def refresh():
            return asyncio.run(refresh_admin_reports(
                bot, self.registry, "sound", day, SUPER, MagicMock(), 4096,
                task="звук", queued_replacement={"source_sunday": old},
            ))

        self.assertTrue(refresh())
        self.assertIn("Алексей", bot.edit_message_text.await_args.args[0])
        self.assertNotIn("Борис", bot.edit_message_text.await_args.args[0])
        self.registry.cancel_schedule_approval("sound", old[:7])
        self.assertTrue(refresh())
        edited = bot.edit_message_text.await_args
        self.assertEqual(edited.kwargs["message_id"], 5)
        self.assertIn("Борис", edited.args[0])
        self.assertNotIn("Алексей", edited.args[0])
        saved, = self.registry.list_admin_reports("sound", day.isoformat())
        self.assertEqual(saved["source_sunday"], new)
        self.assertEqual(saved["assignments"]["звук"]["names"], ["Борис"])
        bot.send_message.assert_not_awaited()

    def test_failed_save_after_resend_retries_acknowledged_id(self):
        iso = FUTURE.isoformat()
        self.registry.save_admin_report("sound", iso, SUPER, 5, ASSIGNMENTS)

        async def edit(*args, **kwargs):
            if kwargs["message_id"] == 5:
                raise RuntimeError("message to edit not found")

        bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=edit),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        )

        def refresh(registry):
            return asyncio.run(refresh_admin_reports(
                bot, registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
                queued_replacement={"source_sunday": None},
            ))

        with patch.object(self.registry, "save_admin_report", side_effect=RuntimeError("busy")):
            self.assertFalse(refresh(self.registry))
            self.assertFalse(refresh(self.registry))
        self.assertTrue(refresh(ServiceRegistry(self.registry.path)))
        bot.send_message.assert_awaited_once()
        self.assertEqual([call.kwargs["message_id"] for call in bot.edit_message_text.await_args_list],
                         [5, 7])
        self.assertEqual(self.registry.list_admin_reports("sound", iso)[0]["message_id"], 7)

    def test_initial_unsaved_report_is_recovered_without_sending_to_removed_admin(self):
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
        )
        with patch.object(self.registry, "save_admin_report", side_effect=RuntimeError("busy")):
            self.assertFalse(asyncio.run(send_admin_reports(
                bot, self.registry, self.registry.get_service("sound"), FUTURE, ASSIGNMENTS,
                SUPER, MagicMock(), 4096,
            )))
        self.registry.add_service_admin(SUPER, "sound", ADMIN)
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
        )))
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [SUPER, ADMIN])
        bot.edit_message_text.assert_not_awaited()
        saved, = self.registry.list_admin_reports("sound", FUTURE.isoformat())
        self.assertEqual(saved["admin_id"], ADMIN)

    def test_cancelled_refresh_rechecks_access_before_late_second_chunk(self):
        from bot.admin_report import pending_report_sends
        iso = FUTURE.isoformat()
        self.registry.save_admin_report("sound", iso, SUPER, 5, ASSIGNMENTS)
        self.registry.add_service_admin(SUPER, "sound", ADMIN)
        self.registry.set_admin_report_template(SUPER, "sound", "A" * 100)

        async def run():
            started, release = asyncio.Event(), asyncio.Event()
            async def accepted(*args, **kwargs):
                started.set()
                await release.wait()
                return SimpleNamespace(message_id=7)
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=accepted), edit_message_text=AsyncMock())
            refresh = asyncio.create_task(refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 32,
                queued_replacement={"source_sunday": None},
            ))
            await asyncio.wait_for(started.wait(), 2)
            refresh.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await refresh
            pending, = pending_report_sends()
            self.registry.remove_service_admin(SUPER, "sound", ADMIN)
            release.set()
            self.assertFalse(await pending)
            bot.send_message.assert_awaited_once()
            self.assertEqual([row["admin_id"] for row in self.registry.list_admin_reports("sound", iso)], [SUPER])
            self.assertTrue(await refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
                queued_replacement={"source_sunday": None},
            ))
            self.assertEqual(bot.edit_message_text.await_args.kwargs["chat_id"], SUPER)
        asyncio.run(run())

    def test_queued_report_timeout_keeps_retry_and_reaches_next_recipient(self):
        admins = (ADMIN, ADMIN + 1)
        for admin in admins:
            self.registry.add_service_admin(SUPER, "sound", admin)
            self.registry.save_admin_report("sound", FUTURE.isoformat(), admin, 5, ASSIGNMENTS)

        async def edit(*args, **kwargs):
            if kwargs["chat_id"] == ADMIN:
                await asyncio.Event().wait()

        bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit), send_message=AsyncMock())
        async def run():
            return await asyncio.wait_for(refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
                queued_replacement={"source_sunday": None},
            ), timeout=2)
        with patch("bot.admin_report._REPORT_OPERATION_TIMEOUT", 0.1):
            self.assertFalse(asyncio.run(run()))
        self.assertEqual([call.kwargs["chat_id"] for call in bot.edit_message_text.await_args_list], list(admins))
        bot.send_message.assert_not_awaited()

    def test_role_change_between_chunks_stops_send_and_preserves_retry(self):
        iso = FUTURE.isoformat()
        self.registry.save_admin_report("sound", iso, SUPER, 5, ASSIGNMENTS)
        self.registry.add_service_admin(SUPER, "sound", ADMIN)
        self.registry.set_admin_report_template(SUPER, "sound", "A" * 100)

        async def revoke(*args, **kwargs):
            self.registry.remove_service_admin(SUPER, "sound", ADMIN)
            return SimpleNamespace(message_id=7)

        bot = SimpleNamespace(send_message=AsyncMock(side_effect=revoke), edit_message_text=AsyncMock())
        # With the minimum screen limit even the truncation notice takes two parts.
        self.assertFalse(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 32)))
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], ADMIN)
        self.assertEqual([row["admin_id"] for row in self.registry.list_admin_reports("sound", iso)], [SUPER])
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
        bot.edit_message_text.assert_awaited_once()
        self.assertEqual(bot.edit_message_text.await_args.kwargs["chat_id"], SUPER)

    def test_super_admin_fallback_stops_when_a_service_admin_is_added_during_edit(self):
        self.registry.save_admin_report("sound", FUTURE.isoformat(), SUPER, 5, ASSIGNMENTS)

        async def change_recipients(*args, **kwargs):
            self.registry.add_service_admin(SUPER, "sound", ADMIN)
            raise RuntimeError("message to edit not found")

        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
                              edit_message_text=AsyncMock(side_effect=change_recipients))
        self.assertFalse(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
        bot.send_message.assert_not_awaited()
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], ADMIN)

    def test_failed_delivery_to_new_admin_preserves_last_report_for_retry(self):
        iso = FUTURE.isoformat()
        self.registry.save_admin_report("sound", iso, SUPER, 5, ASSIGNMENTS)
        self.registry.add_service_admin(SUPER, "sound", ADMIN)
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("network")),
                              edit_message_text=AsyncMock())
        self.assertFalse(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
        self.assertEqual(self.registry.list_admin_reports("sound", iso)[0]["admin_id"], SUPER)
        bot.send_message.side_effect = None
        bot.send_message.return_value = SimpleNamespace(message_id=7)
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
        bot.edit_message_text.assert_not_awaited()
        self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [ADMIN, ADMIN])
        self.assertEqual(self.registry.list_admin_reports("sound", iso), [
            {"admin_id": ADMIN, "message_id": 7, "assignments": ASSIGNMENTS},
        ])

    def test_partial_delivery_retries_from_current_admin_instead_of_removed_admin(self):
        iso = FUTURE.isoformat()
        self.registry.save_admin_report("sound", iso, ADMIN, 5, ASSIGNMENTS)
        for admin_id in (ADMIN + 1, ADMIN + 2):
            self.registry.add_service_admin(SUPER, "sound", admin_id)
        bot = SimpleNamespace(
            edit_message_text=AsyncMock(),
            send_message=AsyncMock(side_effect=[
                SimpleNamespace(message_id=7), RuntimeError("network"), SimpleNamespace(message_id=8),
            ]),
        )
        current = {"звук": {"names": ["Виктор"]}}
        self.assertFalse(asyncio.run(send_admin_reports(
            bot, self.registry, self.registry.get_service("sound"), FUTURE, current,
            SUPER, MagicMock(), 4096,
        )))
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096,
        )))
        self.assertIn("Виктор", bot.send_message.await_args.args[1])
        self.assertEqual(
            [(row["admin_id"], row["assignments"]) for row in self.registry.list_admin_reports("sound", iso)],
            [(ADMIN + 1, current), (ADMIN + 2, current)],
        )

    def test_revocation_during_edit_blocks_next_edit_and_resend(self):
        other = ADMIN + 1
        for admin_id in (ADMIN, other):
            self.registry.add_service_admin(SUPER, "sound", admin_id)
            self.registry.save_admin_report("sound", FUTURE.isoformat(), admin_id, 5, ASSIGNMENTS)
        for removed in (other, ADMIN):
            with self.subTest(removed=removed):
                async def revoke(*args, **kwargs):
                    self.registry.remove_service_admin(SUPER, "sound", removed)
                    if removed == ADMIN:
                        raise RuntimeError("message to edit not found")
                bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock(side_effect=revoke))
                self.assertFalse(asyncio.run(refresh_admin_reports(
                    bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
                bot.edit_message_text.assert_awaited_once()
                self.assertEqual(bot.edit_message_text.await_args.kwargs["chat_id"], ADMIN)
                bot.send_message.assert_not_awaited()

    def test_refresh_reports_partial_failure_and_eventual_success(self):
        self.registry.save_admin_report("sound", FUTURE.isoformat(), SUPER, 5, ASSIGNMENTS)
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock(side_effect=RuntimeError("network")))
        self.assertFalse(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.side_effect = None
        self.assertTrue(asyncio.run(refresh_admin_reports(
            bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096)))

    def test_concurrent_report_refresh_sends_one_message(self):
        async def run():
            started = asyncio.Event()
            release = asyncio.Event()

            async def send(*args, **kwargs):
                started.set()
                await release.wait()
                return SimpleNamespace(message_id=5)

            bot = SimpleNamespace(
                send_message=AsyncMock(side_effect=send), edit_message_text=AsyncMock(),
            )
            service = self.registry.get_service("sound")

            async def deliver():
                await send_admin_reports(
                    bot, self.registry, service, FUTURE, ASSIGNMENTS,
                    SUPER, MagicMock(), 4096,
                )

            first = asyncio.create_task(deliver())
            await started.wait()
            second = asyncio.create_task(deliver())
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)
            bot.send_message.assert_awaited_once()
            bot.edit_message_text.assert_awaited_once()
            self.assertEqual(bot.send_message.await_args.args[0], SUPER)
            self.assertEqual(bot.edit_message_text.await_args.kwargs["chat_id"], SUPER)
            self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 5)
            self.assertEqual(
                [(report["admin_id"], report["message_id"]) for report in
                 self.registry.list_admin_reports("sound", FUTURE.isoformat())],
                [(SUPER, 5)],
            )

        asyncio.run(run())

    def test_range_report_preserves_source_week_on_refresh(self):
        async def run():
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)),
                edit_message_text=AsyncMock(),
            )
            service = self.registry.get_service("sound")
            day = date(2026, 10, 29)
            with self.assertRaisesRegex(ValueError, "воскресеньем"):
                await send_admin_reports(
                    bot, self.registry, service, day, ASSIGNMENTS, SUPER,
                    MagicMock(), 4096, source_sunday="2026-10-29",
                )
            bot.send_message.assert_not_awaited()
            with patch.object(
                self.registry, "list_replacements",
                wraps=self.registry.list_replacements,
            ) as replacements:
                await send_admin_reports(
                    bot, self.registry, service, day, ASSIGNMENTS, SUPER,
                    MagicMock(), 4096, source_sunday="2026-11-01",
                )
                self.assertEqual(
                    self.registry.list_admin_reports("sound", day.isoformat())[0][
                        "source_sunday"
                    ],
                    "2026-11-01",
                )
                self.registry.set_confirmation(
                    "sound", day.isoformat(), "звук", MEMBER, "confirmed"
                )
                await refresh_admin_reports(
                    bot, self.registry, "sound", day, SUPER, MagicMock(), 4096,
                )
                self.assertEqual(
                    replacements.call_args.kwargs["source_sunday"], "2026-11-01"
                )
                self.assertIn("подтвердил(а) — Алексей", bot.edit_message_text.await_args.args[0])
                with self.assertRaisesRegex(ValueError, "другой недели"):
                    await send_admin_reports(
                        bot, self.registry, service, day, ASSIGNMENTS, SUPER,
                        MagicMock(), 4096, source_sunday="2026-10-25",
                    )
                self.assertEqual(bot.send_message.await_count, 1)

        asyncio.run(run())

    def test_range_report_refresh_uses_current_replacements(self):
        async def run():
            self.registry.set_responsible_contact(
                SUPER, "sound", "звук", "Борис", 4005,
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
            snapshot = schedule_plan.approved_range_week(
                self.registry, "sound", date.fromisoformat(sunday),
            )
            assignments = {
                event_day.isoformat(): {
                    task: {"names": names, "is_informational": False}
                    for task, names in tasks.items()
                }
                for event_day, tasks in snapshot[2].items()
            }
            bot = SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=5),
                ),
                edit_message_text=AsyncMock(),
            )
            service = self.registry.get_service("sound")
            await send_admin_reports(
                bot, self.registry, service, date.fromisoformat(sunday),
                assignments, SUPER, MagicMock(), 4096,
                source_sunday=sunday,
            )
            self.registry.set_replacement(
                "sound", "2026-11-02", "звук", "Алексей", "Борис",
                4005, "", "admin", SUPER,
            )

            await refresh_admin_reports(
                bot, self.registry, "sound", date(2026, 11, 2), SUPER,
                MagicMock(), 4096, task="звук",
            )

            updated_text = bot.edit_message_text.await_args.args[0]
            self.assertIn("Борис", updated_text)
            self.assertNotIn("Алексей", updated_text)
            saved = self.registry.list_admin_reports(
                "sound", f"{sunday}#range",
            )[0]["assignments"]
            self.assertEqual(
                saved["2026-11-02"]["звук"]["names"], ["Борис"],
            )

        asyncio.run(run())

    def test_report_sent_once_then_edited(self):
        async def run():
            self.registry.add_service_admin(SUPER, "sound", ADMIN)
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)),
                edit_message_text=AsyncMock(),
            )
            service = self.registry.get_service("sound")
            await send_admin_reports(
                bot, self.registry, service, FUTURE, ASSIGNMENTS, SUPER,
                MagicMock(), 4096,
            )
            self.assertEqual(bot.send_message.await_args.args[0], ADMIN)
            self.assertEqual(
                self.registry.list_admin_reports("sound", FUTURE.isoformat()),
                [{"admin_id": ADMIN, "message_id": 5, "assignments": ASSIGNMENTS}],
            )
            # Повторное напоминание той же даты редактирует отчёт.
            await send_admin_reports(
                bot, self.registry, service, FUTURE, ASSIGNMENTS, SUPER,
                MagicMock(), 4096,
            )
            self.assertEqual(bot.send_message.await_count, 1)
            self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 5)

            self.registry.set_confirmation(
                "sound", FUTURE.isoformat(), "звук", MEMBER, "confirmed"
            )
            await refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096
            )
            self.assertIn(
                "подтвердил(а) — Алексей",
                bot.edit_message_text.await_args.args[0],
            )

        asyncio.run(run())

    def test_removed_admin_stops_getting_updates_and_deleted_report_resent(self):
        async def run():
            other = 23456
            self.registry.add_service_admin(SUPER, "sound", ADMIN)
            self.registry.add_service_admin(SUPER, "sound", other)
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)),
                edit_message_text=AsyncMock(),
            )
            service = self.registry.get_service("sound")
            await send_admin_reports(
                bot, self.registry, service, FUTURE, ASSIGNMENTS, SUPER,
                MagicMock(), 4096,
            )
            self.registry.remove_service_admin(SUPER, "sound", other)
            # Админ удалил отчёт: правка не удаётся — отчёт отправляется заново.
            bot.edit_message_text.side_effect = RuntimeError("message to edit not found")
            bot.send_message.reset_mock()
            bot.send_message.return_value = SimpleNamespace(message_id=9)
            await refresh_admin_reports(
                bot, self.registry, "sound", FUTURE, SUPER, MagicMock(), 4096
            )
            edited = [
                call.kwargs["chat_id"]
                for call in bot.edit_message_text.await_args_list
            ]
            self.assertNotIn(other, edited)
            self.assertEqual(
                [call.args[0] for call in bot.send_message.await_args_list],
                [ADMIN],
            )
            self.assertEqual(
                self.registry.list_admin_reports("sound", FUTURE.isoformat()),
                [{"admin_id": ADMIN, "message_id": 9, "assignments": ASSIGNMENTS}],
            )

        asyncio.run(run())

    def test_without_service_admins_report_goes_to_super_admin(self):
        async def run():
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
                edit_message_text=AsyncMock(),
            )
            await send_admin_reports(
                bot, self.registry, self.registry.get_service("sound"), FUTURE,
                ASSIGNMENTS, SUPER, MagicMock(), 4096,
            )
            self.assertEqual(bot.send_message.await_args.args[0], SUPER)

        asyncio.run(run())


class PersonalAnswerHandlerTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.context = SimpleNamespace(
            interaction_logger=MagicMock(),
            debug_logger=MagicMock(),
            admin_id=SUPER,
            group_chat_id=-100,
            timezone=ZoneInfo("UTC"),
            service_registry=self.registry,
            bot=SimpleNamespace(
                send_message=AsyncMock(),
                delete_message=AsyncMock(),
                edit_message_text=AsyncMock(),
            ),
            on_assignment_declined=AsyncMock(),
        )
        dispatcher = SimpleNamespace(include_router=MagicMock())
        register(dispatcher, self.context)
        routers = [call.args[0] for call in dispatcher.include_router.call_args_list]
        self.admin_router = routers[0]
        self.handlers = {
            handler.callback.__name__: handler.callback
            for router in routers
            for handler in router.callback_query.handlers
        }

    def _press(self, data, user_id=MEMBER):
        callback = SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=user_id),
            message=SimpleNamespace(
                text="Напоминание", edit_text=AsyncMock(),
                chat=SimpleNamespace(type="private", id=user_id),
            ),
            answer=AsyncMock(),
        )
        asyncio.run(self.handlers["on_personal_answer"](callback))
        return callback

    def _button(self, label, event_date=FUTURE):
        keyboard = build_personal_answer_kb("sound", event_date, "звук")
        return next(
            button.callback_data
            for button in keyboard.inline_keyboard[0]
            if button.text == label
        )

    def test_confirm_is_saved_and_message_marked(self):
        callback = self._press(self._button("✅ Принял"))
        self.assertEqual(
            self.registry.get_confirmation(
                "sound", FUTURE.isoformat(), "звук", MEMBER
            ),
            "confirmed",
        )
        self.assertIn("✅ Подтверждено", callback.message.edit_text.await_args.args[0])
        self.context.on_assignment_declined.assert_not_awaited()

    def test_decline_notifies_admins_and_starts_replacement(self):
        self.registry.add_service_admin(SUPER, "sound", ADMIN)
        self._press(self._button("🚫 Не смогу"))
        self.context.on_assignment_declined.assert_awaited_once_with(
            "sound", FUTURE, "звук", "Алексей", telegram_id=MEMBER
        )
        notices = [
            call.args for call in self.context.bot.send_message.await_args_list
            if call.args[0] == ADMIN
        ]
        self.assertEqual(len(notices), 1)
        self.assertIn("Алексей не сможет", notices[0][1])
        self.assertIn("«звук»", notices[0][1])
        # Повторное нажатие ничего не запускает заново.
        self._press(self._button("🚫 Не смогу"))
        self.assertEqual(self.context.on_assignment_declined.await_count, 1)
        self.assertEqual(self.context.bot.send_message.await_count, 1)

    def test_decline_without_reachable_admins_says_so(self):
        self.context.bot.send_message.side_effect = RuntimeError("blocked")
        callback = self._press(self._button("🚫 Не смогу"))
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("сообщить админам не удалось", text)
        self.assertEqual(
            callback.message.edit_text.await_args.kwargs["parse_mode"], "HTML"
        )

    def test_answer_keeps_formatting_and_long_text_only_drops_buttons(self):
        callback = SimpleNamespace(
            data=self._button("✅ Принял"),
            from_user=SimpleNamespace(id=MEMBER),
            message=SimpleNamespace(
                text="Заголовок", html_text="<b>Заголовок</b>",
                edit_text=AsyncMock(), edit_reply_markup=AsyncMock(),
                chat=SimpleNamespace(type="private", id=MEMBER),
            ),
            answer=AsyncMock(),
        )
        asyncio.run(self.handlers["on_personal_answer"](callback))
        self.assertEqual(
            callback.message.edit_text.await_args.args[0],
            "<b>Заголовок</b>\n\n✅ Подтверждено",
        )
        self.registry.set_confirmation(
            "sound", FUTURE.isoformat(), "звук", MEMBER, "declined"
        )
        callback.message.html_text = "x" * 4096
        callback.message.edit_text.reset_mock()
        asyncio.run(self.handlers["on_personal_answer"](callback))
        callback.message.edit_text.assert_not_awaited()
        callback.message.edit_reply_markup.assert_awaited_with(reply_markup=None)

    def test_stranger_and_stale_buttons_rejected(self):
        callback = self._press(self._button("✅ Принял"), user_id=5555)
        self.assertIn("не привязаны", callback.answer.await_args.args[0])
        stale = self._press(self._button("✅ Принял", date(2000, 1, 2)))
        self.assertIn("устарело", stale.answer.await_args.args[0])
        broken = self._press("pcf:x:sound:20990104:abc")
        self.assertIn("Некорректные", broken.answer.await_args.args[0])


class ReportTemplateEditorTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.registry.add_service_admin(SUPER, "sound", ADMIN)
        self.context = SimpleNamespace(
            interaction_logger=MagicMock(),
            debug_logger=MagicMock(),
            admin_id=SUPER,
            group_chat_id=-100,
            timezone=ZoneInfo("UTC"),
            service_registry=self.registry,
            bot=SimpleNamespace(send_message=AsyncMock(), delete_message=AsyncMock()),
        )
        dispatcher = SimpleNamespace(include_router=MagicMock())
        register(dispatcher, self.context)
        self.router = dispatcher.include_router.call_args_list[0].args[0]

    def _handler(self, name, kind="callback_query"):
        return next(
            item.callback
            for item in getattr(self.router, kind).handlers
            if item.callback.__name__ == name
        )

    def _message(self, text):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN),
            chat=SimpleNamespace(type="private", id=ADMIN),
            text=text, users_shared=None, chat_shared=None,
            answer=AsyncMock(),
        )

    async def _click(self, message, label):
        markup = message.answer.await_args.kwargs["reply_markup"]
        button = next(
            button for row in markup.inline_keyboard for button in row
            if button.text.endswith(label)
        )
        callback = SimpleNamespace(
            data=button.callback_data,
            from_user=SimpleNamespace(id=ADMIN),
            message=SimpleNamespace(
                chat=SimpleNamespace(type="private", id=ADMIN),
                answer=AsyncMock(),
            ),
            answer=AsyncMock(),
        )
        prefix = button.callback_data.split(":", 1)[0]
        name = {
            "notify_back": "on_notification_edit_back",
            "notify_finish": "on_notification_setting_finish",
        }.get(prefix, "on_group_reminder_action")
        await self._handler(name)(callback)
        return callback.message

    async def _type(self, text):
        message = self._message(text)
        await self._handler("on_service_parameter", "message")(message)
        return message

    def test_edit_back_reset_and_save(self):
        async def run():
            selection = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=ADMIN),
                message=self._message(""),
                answer=AsyncMock(),
            )
            await self._handler("on_service_selected")(selection)
            report = await self._click(selection.message, "Отчёт админам")
            self.assertIn("встроенный шаблон", report.answer.await_args.args[0])
            prompt = await self._click(report, "Изменить")
            back = await self._click(prompt, "Назад без изменения")
            self.assertIn("отчёт админам", back.answer.await_args.args[0])

            await self._click(back, "Изменить")
            wrong = await self._type("{task}")
            self.assertIn("❌", wrong.answer.await_args.args[0])
            saved = await self._type("{service_name}: {confirmation_status}")
            self.assertIn(
                "{service_name}: {confirmation_status}",
                saved.answer.await_args.args[0],
            )
            # До «Завершить» шаблон в базе не меняется.
            self.assertIsNone(
                self.registry.get_service("sound")["admin_report_template"]
            )
            menu = await self._click(saved, "К настройкам")
            await self._click(menu, "Завершить и сохранить")
            self.assertEqual(
                self.registry.get_service("sound")["admin_report_template"],
                "{service_name}: {confirmation_status}",
            )

        asyncio.run(run())

    def test_untouched_session_keeps_other_admins_template(self):
        async def run():
            selection = SimpleNamespace(
                data="service:service_notify:sound",
                from_user=SimpleNamespace(id=ADMIN),
                message=self._message(""),
                answer=AsyncMock(),
            )
            await self._handler("on_service_selected")(selection)
            self.registry.set_admin_report_template(
                SUPER, "sound", "{service_name}"
            )
            await self._click(selection.message, "Завершить и сохранить")
            self.assertEqual(
                self.registry.get_service("sound")["admin_report_template"],
                "{service_name}",
            )

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()

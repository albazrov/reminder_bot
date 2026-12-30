import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing
import logging
import tempfile
import unittest
import unittest.mock
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from openpyxl import load_workbook
from PIL import Image

from bot import readiness, schedule_plan
from bot.presentation import task_emoji
from bot.excel_parser import (
    RosterMember,
    ServiceAssignment,
    ServiceEvent,
    parse_service_events,
)
from bot.service_registry import ServiceRegistry
from bot.ui import plain_text

TZ = ZoneInfo("Europe/Moscow")
LOG = logging.getLogger("test-schedule-plan")
LOG.addHandler(logging.NullHandler())
LOG.propagate = False


def fake_bot():
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=11)),
        send_poll=AsyncMock(return_value=SimpleNamespace(
            message_id=12, poll=SimpleNamespace(id="poll-1"),
        )),
        stop_poll=AsyncMock(),
        edit_message_text=AsyncMock(),
        pin_chat_message=AsyncMock(),
        unpin_chat_message=AsyncMock(),
        delete_message=AsyncMock(),
    )


def event(day: date, *pairs: tuple[str, str]) -> ServiceEvent:
    return ServiceEvent(
        "sound", day,
        tuple(ServiceAssignment(task, name) for task, name in pairs),
    )


class SchedulePlanTest(unittest.TestCase):
    def test_edit_period_uses_assignment_day_and_flexible_window(self):
        day = "2026-12-13"
        task = {"name": "уборка", "window": [-2, 1]}
        plan = {"tasks": [task], "slots": {day: {"уборка": ["a"]}}}
        self.assertEqual(schedule_plan.plan_period(plan, day, {}), ("range", "11.12–14.12"))
        people = {"a": {"key": "a", "day_offset": -1}}
        self.assertEqual(schedule_plan.plan_period(plan, day, people), ("date", "12.12"))
        plan["slots"][day]["уборка"].append("b")
        self.assertEqual(schedule_plan.plan_period(plan, day, people), ("week", "50 нед. 07.12–14.12"))

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.registry = ServiceRegistry(
            Path(self.temp_dir.name) / "registry.sqlite3"
        )
        self.registry.initialize(1001, -10001)
        self.registry.set_group_chat(1001, "sound", -1005555, enabled=True)
        self.registry.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук", "сборка")),
            RosterMember("Борис", ("звук",)),
            RosterMember("Дмитрий", ("сборка",)),
        ]})
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "Алексей", 501, "alex"
        )
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "Борис", 502
        )
        self.registry.set_responsible_contact(
            1001, "sound", "сборка", "Глеб", 503
        )
        self.bot = fake_bot()
        self.run = asyncio.run(readiness.launch_run(
            self.bot, self.registry, self.service(), 2026, 11,
            datetime(2026, 10, 22, 20, 0, tzinfo=TZ), TZ, LOG, 4096,
        ))
        record = self.registry.record_readiness_answer
        record("poll-1", 501, "alex", "Алексей", ["2026-11-01", "2026-11-08"])
        record("poll-1", 502, "", "Борис", ["2026-11-01", "2026-11-15"])
        record("poll-1", 503, "", "Глеб", ["2026-11-01", "2026-11-08"])
        self.registry.close_readiness_run(self.run["id"])
        self.run = self.registry.get_readiness_run_by_id(self.run["id"])

    def service(self):
        return self.registry.get_service("sound")

    def people(self):
        return self.registry.readiness_people("sound")

    def draft(self, loader=None):
        return asyncio.run(
            schedule_plan.build_draft(self.registry, self.run, loader, LOG)
        )

    def max_schedule_draft(self):
        dates = self.run["dates"]
        return self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=self.run["id"], dates=dates,
            tasks=schedule_plan.plan_tasks(self.registry, "sound"),
            slots={day: {"звук": ["Алексей"], "сборка": ["Дмитрий"]} for day in dates},
            last_served={},
        )

    def test_max_publication_retries_independently_and_ignores_unchanged_schedule(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            code = self.registry.issue_max_link_code(1001, "sound")
            self.registry.redeem_max_link_code(code, -9001, "Команда")
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            plan = self.max_schedule_draft()
            session.request.assert_not_called()
            self.bot.send_message.reset_mock()
            response.status = 503
            first = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            )
            self.assertTrue(first["telegram_sent"])
            self.assertTrue(first["max_failed"])
            self.bot.send_message.assert_awaited_once()
            response.status = 200
            self.assertTrue(await client.deliver(self.registry, LOG))
            first_text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("График на ноябрь 2026 утверждён", first_text)
            self.assertIn("Алексей", first_text)
            self.assertNotIn("tg://", first_text)

            session.request.reset_mock()
            repeated = await schedule_plan.publish(
                self.bot, self.registry, {**self.service(), "schedule_publication_update": "new"},
                first, 1001, LOG, 4096,
            )
            self.assertTrue(repeated["telegram_sent"])
            self.assertTrue(repeated["max_unchanged"])
            self.bot.send_message.assert_awaited_once()
            session.request.assert_not_called()

            slots = first["slots"]
            slots["2026-11-15"]["сборка"] = ["Глеб"]
            changed = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
            self.bot.edit_message_text.side_effect = OSError("Telegram offline")
            second = await schedule_plan.publish(
                self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
            )
            self.assertTrue(second["telegram_failed"])
            self.assertFalse(second["max_failed"])
            self.assertEqual(second["approved"], changed["slots"])
            updated_text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("График на ноябрь 2026 обновлён", updated_text)
            self.assertIn("Глеб", updated_text)

            session.request.reset_mock()
            self.bot.edit_message_text.side_effect = None
            self.bot.send_message.return_value = SimpleNamespace(message_id=12)
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), second, 1001, LOG, 4096,
                approved_only=True,
            )
            session.request.assert_not_called()

        asyncio.run(run())

    def test_rename_between_failed_max_post_and_retry_updates_both_chats(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            response.status = 503
            service = {**self.service(), "schedule_publication_update": "new"}
            result = await schedule_plan.publish(
                self.bot, self.registry, service, self.max_schedule_draft(), 1001, LOG, 4096,
            )
            self.assertTrue(result["max_failed"])
            self.registry.set_service_member_short_name(1001, "sound", "Алексей", "Лёша")
            response.status = 200
            self.bot.send_message.reset_mock()
            await schedule_plan.publish(self.bot, self.registry, service, result, 1001, LOG, 4096, approved_only=True)
            self.bot.send_message.assert_awaited_once()
            self.assertIn("Лёша", self.bot.send_message.await_args.args[1])
            self.assertIn("Лёша", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_max_signature_keeps_legacy_hash_for_empty_warnings_and_normalizes_fixed_days(self):
        import hashlib

        week = "2026-11-01"
        assignments = {week: {"звук": ["Алексей"]}}
        task = {"name": "звук", "needed": 1}
        slots = {week: {"звук": ["Алексей"]}}
        plan = {"approved": slots, "tasks": [task], "approved_fixed_days": {week: {}}, "max_legacy_warnings": []}
        task_format = {"звук": {key: task.get(key) for key in ("window", "needed", "max", "default_day", "day")}}

        def old_hash(days):
            return hashlib.sha256(json.dumps([assignments, task_format, days, slots], sort_keys=True).encode()).hexdigest()

        with unittest.mock.patch.object(schedule_plan, "_max_schedule_assignments", return_value=assignments):
            canonical, _ = schedule_plan.max_schedule_version(self.registry, plan, [])
            compatible, _ = schedule_plan.max_schedule_version(
                self.registry, plan, [], previous_signature=old_hash({week: {}}),
            )
            with_warning, _ = schedule_plan.max_schedule_version(
                self.registry, {**plan, "approval_warnings": ["Предупреждение"]}, [],
            )

            saved_warning = {**plan, "approval_warnings": ["Предупреждение"], "max_legacy_warnings": ["Предупреждение"]}
            legacy = old_hash({week: {}})
            self.assertEqual(schedule_plan.max_schedule_version(
                self.registry, saved_warning, [], previous_signature=legacy,
            )[0], legacy)
            self.assertEqual(schedule_plan.max_schedule_version(
                self.registry, {**saved_warning, "max_legacy_warnings": []}, [], previous_signature=legacy,
            )[0], with_warning)
        self.assertNotEqual(canonical, old_hash({}))
        self.assertEqual(compatible, old_hash({week: {}}))
        self.assertNotEqual(with_warning, canonical)

    def test_upgrade_captures_legacy_warnings_once(self):
        plan = self.max_schedule_draft()
        self.registry.approve_schedule_plan(
            1001, "sound", plan["month"], plan["slots"], chat_id=None, message_id=None,
        )
        with self.registry._connection() as connection:
            connection.execute("ALTER TABLE schedule_plans DROP COLUMN max_legacy_warnings_json")
            connection.execute("UPDATE schedule_plans SET approval_warnings_json=?", (json.dumps(["Прежнее"]),))
        self.registry.initialize(1001, -10001)
        with self.registry._connection() as connection:
            connection.execute("UPDATE schedule_plans SET approval_warnings_json='[]'")
        self.registry.initialize(1001, -10001)
        current = self.registry.get_schedule_plan("sound", plan["month"])
        self.assertEqual(current["max_legacy_warnings"], ["Прежнее"])
        self.assertEqual(current["approval_warnings"], [])

    def test_max_publication_updates_range_boundary_and_fixed_day(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
            self.registry.set_group_chat(1001, "sound", None, enabled=True)
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            day = "2026-11-08"

            async def publish_draft(end, *, fixed=False):
                plan = self.registry.save_schedule_draft(
                    "sound", "2026-11", run_id=None, dates=[day],
                    tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-1, end], "default_day": -1}],
                    slots={day: {"звук": ["Алексей"]}}, last_served={},
                )
                if fixed:
                    plan = self.registry.set_schedule_day(1001, "sound", "2026-11", day, "Алексей", -1)
                return await schedule_plan.publish(
                    self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                )

            await publish_draft(1)
            changed = await publish_draft(2)
            self.assertFalse(changed["max_unchanged"])
            self.assertIn("10.11 (вт)", session.request.call_args.kwargs["json"]["text"])
            fixed = await publish_draft(2, fixed=True)
            self.assertFalse(fixed["max_unchanged"])
            text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("07.11 (сб)", text)
            self.assertNotIn("10.11 (вт)", text)
            self.assertEqual(session.request.call_count, 3)

        asyncio.run(run())

    def test_max_binding_waits_for_explicit_publication_of_existing_schedule(self):
        from bot.replacement import assign_replacement
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            plan = await schedule_plan.publish(
                self.bot, self.registry, self.service(), self.max_schedule_draft(), 1001, LOG, 4096,
            )
            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", "Алексей", {"name": "Борис"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.assert_called_once()
            self.assertEqual(session.request.call_args.kwargs["json"]["text"],
                             "Чат назначен для служения «ЗВУК». Сюда будут приходить "
                             "уведомления о графике и напоминания о служении.")
            session.request.reset_mock()
            published = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096, approved_only=True,
            )
            self.assertFalse(published["max_unchanged"])
            session.request.assert_called_once()
            self.assertIn("Борис", session.request.call_args.kwargs["json"]["text"])
            session.request.reset_mock()

            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", "Борис", {"name": "Глеб"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            session.request.assert_called_once()
            self.assertIn("Борис → Глеб", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_max_replacement_rendering_failure_preserves_replacement_and_telegram(self):
        from bot.replacement import assign_replacement
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), self.max_schedule_draft(), 1001, LOG, 4096,
            )
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            with unittest.mock.patch.object(schedule_plan, "max_publication_payload", side_effect=ValueError):
                self.assertTrue(await assign_replacement(
                    self.bot, self.registry, self.service(), date(2026, 11, 1),
                    "звук", "Алексей", {"name": "Борис"}, source="admin", actor_id=1001,
                    admin_actor_id=1001, logger=LOG, report_limit=4096,
                ))
            telegram_group = [
                call.args[1] for call in self.bot.send_message.await_args_list if call.args[0] == -1005555
            ]
            self.assertEqual(len(telegram_group), 1)
            self.assertIn("Борис", telegram_group[0])
            self.assertEqual(self.registry.list_replacements("sound", "2026-11-01")[0]["new_name"], "Борис")
            session.request.assert_not_called()
            self.assertTrue(await client.deliver(self.registry, LOG))
            session.request.assert_called_once()
            self.assertIn("Алексей → Борис", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_max_replacement_snapshot_failure_preserves_replacement_and_telegram(self):
        from bot.replacement import assign_replacement
        from bot.service_registry import ReplacementResolutionError
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            plan = await schedule_plan.publish(
                self.bot, self.registry, self.service(), self.max_schedule_draft(), 1001, LOG, 4096,
            )
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            list_replacements = self.registry.list_replacements

            def replacements(service_id, event_date, **kwargs):
                if event_date == "2026-11-08":
                    raise ReplacementResolutionError("Неоднозначная неделя старой замены")
                return list_replacements(service_id, event_date, **kwargs)

            with unittest.mock.patch.object(self.registry, "list_replacements", side_effect=replacements):
                self.assertTrue(await assign_replacement(
                    self.bot, self.registry, self.service(), date(2026, 11, 1),
                    "звук", "Алексей", {"name": "Борис"}, source="admin", actor_id=1001,
                    admin_actor_id=1001, logger=LOG, report_limit=4096,
                ))
            messages = self.bot.send_message.await_args_list
            telegram_group = [call.args[1] for call in messages if call.args[0] == -1005555]
            self.assertEqual(len(telegram_group), 1)
            self.assertIn("Борис", telegram_group[0])
            self.assertTrue(any("MAX" in call.args[1] for call in messages if call.args[0] == 1001))
            self.assertEqual(self.registry.list_replacements("sound", "2026-11-01")[0]["new_name"], "Борис")
            session.request.assert_not_called()
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096, approved_only=True,
            )
            session.request.assert_called_once()
            self.assertIn("Алексей → Борис", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_max_replacement_preserves_flexible_and_fixed_dates(self):
        from bot.replacement import assign_replacement
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
            self.registry.set_group_chat(1001, "sound", None, enabled=True)
            dates = ["2026-11-08", "2026-11-15"]
            self.registry.save_schedule_draft(
                "sound", "2026-11", run_id=None, dates=dates,
                tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-1, 2], "default_day": -1}],
                slots={day: {"звук": ["Алексей"]} for day in dates}, last_served={},
            )
            plan = self.registry.set_schedule_day(1001, "sound", "2026-11", dates[1], "Алексей", -1)
            await schedule_plan.publish(self.bot, self.registry, self.service(), plan, 1001, LOG, 4096)
            session.request.reset_mock()
            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 7),
                "звук", "Алексей", {"name": "Борис"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            session.request.assert_called_once()
            text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("07.11 (сб) – 10.11 (вт)", text)
            self.assertIn("14.11 (сб)", text)
            self.assertNotIn("17.11 (вт)", text)
            self.assertIn("Алексей → Борис", text)

        asyncio.run(run())

    def test_telegram_publication_and_replacement_keep_legacy_positive_chat_address(self):
        from bot.replacement import assign_replacement

        async def run():
            self.registry.set_group_chat(1001, "sound", 1005555, enabled=True)
            self.bot.send_message.reset_mock()
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), self.max_schedule_draft(), 1001, LOG, 4096,
            )
            self.bot.send_message.assert_awaited_once()
            self.assertEqual(self.bot.send_message.await_args.args[0], 1005555)
            self.bot.send_message.reset_mock()
            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", "Алексей", {"name": "Борис"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            self.assertTrue(any(call.args[0] == 1005555 for call in self.bot.send_message.await_args_list))

        asyncio.run(run())

    def test_max_only_publication_and_replacement(self):
        from bot.replacement import assign_replacement
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            code = self.registry.issue_max_link_code(1001, "sound")
            self.registry.redeem_max_link_code(code, -9001, "Команда")
            with self.registry._connection() as connection:
                connection.execute("UPDATE services SET group_chat_id=NULL WHERE id='sound'")
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            self.registry.set_service_task_schedule_label(1001, "sound", "звук", True)
            self.registry.set_service_task_schedule_label(1001, "sound", "сборка", False)
            plan = self.max_schedule_draft()
            published = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            )
            self.assertIsNotNone(published["approved"])
            self.assertFalse(published["telegram_sent"])
            self.bot.send_message.assert_not_awaited()
            session.request.assert_called_once()
            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", published["approved"]["2026-11-01"]["звук"][0],
                {"name": "Новый участник"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            self.assertEqual(session.request.call_count, 2)
            text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("График на ноябрь 2026 обновлён", text)
            self.assertIn("→ Новый участник", text)
            self.assertIn("🗓 01.11\n  🎚️ звук\n    • Новый участник\n  • Дмитрий", text)
            self.assertIn("🗓 08.11\n  🎚️ звук\n    • Алексей", text)

            current = self.registry.get_schedule_plan("sound", "2026-11")
            with unittest.mock.patch.object(
                self.registry, "approve_schedule_plan", wraps=self.registry.approve_schedule_plan,
            ) as approve:
                await schedule_plan.publish(
                    self.bot, self.registry, self.service(), current, 1001, LOG, 4096,
                )
                approve.assert_not_called()
            self.assertEqual(session.request.call_count, 2)
            self.assertEqual(
                self.registry.list_replacements("sound", "2026-11-01")[0]["new_name"],
                "Новый участник",
            )

        asyncio.run(run())

    def import_max_excel_schedule(self, name):
        imported = schedule_plan.excel_plan(
            self.registry, "sound", 2026, 11,
            [event(date(2026, 11, 1), ("звук", name), ("сборка", "Дмитрий"))],
        )
        return self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=imported["dates"],
            tasks=imported["tasks"], slots=imported["slots"], days=imported["days"],
            approved_slot_days=schedule_plan.approved_slot_days(imported, self.people()),
        )

    def test_max_candidate_from_former_editor_does_not_block_new_code(self):
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(1001, "sound"), -9001, "Первый чат",
        )
        self.registry.add_service_admin(1001, "sound", 2002)
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(2002, "sound"), -9002, "Кандидат",
        )
        with self.assertRaises(ValueError):
            self.registry.issue_max_link_code(1001, "sound")
        self.registry.remove_service_admin(1001, "sound", 2002)

        code = self.registry.issue_max_link_code(1001, "sound")
        self.registry.redeem_max_link_code(code, -9003, "Новый кандидат")
        self.assertEqual(self.service()["max_chat_id"], -9001)
        pending = self.registry.pending_max_link(1001, "sound")
        self.registry.confirm_max_link(1001, "sound", pending["digest"][:12])
        self.assertEqual(self.service()["max_chat_id"], -9003)

    def test_first_max_binding_survives_history_rendering_failure(self):
        plan = self.import_max_excel_schedule("Алексей")
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096, approved_only=True,
        ))
        with unittest.mock.patch.object(schedule_plan, "max_schedule_version", side_effect=RuntimeError("test")):
            with self.assertLogs("bot.service_registry", level="ERROR"):
                self.registry.redeem_max_link_code(
                    self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
                )

        self.assertEqual(self.service()["max_chat_id"], -9001)
        self.assertIsNone(self.registry.max_schedule_publication("sound", plan["month"]))
        self.assertEqual(len(self.registry.pending_max_messages("sound")), 1)

    def test_first_max_binding_preserves_unpublished_excel_update(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            first = self.import_max_excel_schedule("Алексей")
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), first, 1001, LOG, 4096, approved_only=True,
            )
            updated = self.import_max_excel_schedule("Борис")
            self.assertTrue(updated["publication_stale"])
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), updated, 1001, LOG, 4096, approved_only=True,
            )
            session.request.assert_called_once()
            text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("График на ноябрь 2026 обновлён", text)
            self.assertIn("Борис", text)

        asyncio.run(run())

    def test_max_only_excel_publication_compares_successive_imports(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            self.registry.set_group_chat(1001, "sound", None, enabled=True)
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            for name in ("Алексей", "Борис", "Борис"):
                plan = self.import_max_excel_schedule(name)
                await schedule_plan.publish(
                    self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                    approved_only=True,
                )
            first, second = [call.kwargs["json"]["text"] for call in session.request.call_args_list]
            self.assertIn("График на ноябрь 2026 утверждён", first)
            self.assertIn("График на ноябрь 2026 обновлён", second)
            self.assertIn("01.11 «звук»: Алексей → Борис", second)
            self.assertIn("Борис", second.partition("Алексей → Борис")[0])
            self.bot.send_message.assert_not_awaited()

        asyncio.run(run())

    def test_max_replacement_does_not_publish_unannounced_excel_import(self):
        from bot.replacement import assign_replacement
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            plan = self.import_max_excel_schedule("Алексей")
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                approved_only=True,
            )
            session.request.reset_mock()
            self.import_max_excel_schedule("Борис")

            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", "Борис", {"name": "Новый участник"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))

            session.request.assert_not_called()
            self.assertEqual(
                self.registry.list_replacements("sound", "2026-11-01")[0]["new_name"],
                "Новый участник",
            )

        asyncio.run(run())

    def test_manual_max_only_heading_matches_preview_and_show_changes(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            self.registry.set_group_chat(1001, "sound", None, enabled=True)
            await client.deliver(self.registry, LOG)
            self.registry.set_readiness_settings(
                1001, "sound", plan_title_template="План {month}", plan_update_template="Правки {month}",
            )
            plan = self.import_max_excel_schedule("Алексей")
            for note, changes, heading in (
                ("Первый абзац", True, "План ноябрь 2026"),
                ("Второй абзац", True, "Правки ноябрь 2026"),
                ("Третий абзац", False, "План ноябрь 2026"),
            ):
                self.registry.set_schedule_publication_show_changes(1001, "sound", changes)
                service = self.service()
                self.assertFalse(plan.get("message_ids"))
                self.assertEqual(schedule_plan.publication_is_update(self.registry, service, plan),
                                 heading.startswith("Правки"))
                preview = schedule_plan.approved_publication_preview(self.registry, service, plan, extra_text=note)
                prefix = f"{heading}\n\n{note}\n\n"
                self.assertTrue(preview.startswith(prefix))
                session.request.reset_mock()
                plan = await schedule_plan.publish(
                    self.bot, self.registry, service, plan, 1001, LOG, 4096,
                    approved_only=True, extra_text=note, expected_text=preview,
                )
                session.request.assert_called_once()
                self.assertTrue(session.request.call_args.kwargs["json"]["text"].startswith(prefix))
            self.registry.set_readiness_settings(1001, "sound", plan_title_template=None, plan_update_template=None)
            preview = schedule_plan.approved_publication_preview(self.registry, self.service(), plan)
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096, approved_only=True,
                expected_text=preview,
            )
            self.assertEqual(preview.splitlines()[0], session.request.call_args.kwargs["json"]["text"].splitlines()[0])
            self.assertIn("ноябрь 2026 утверждён", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_manual_note_and_multiline_title_in_both_chats(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            self.registry.set_readiness_settings(
                1001, "sound", plan_title_template="План {service_name}\nНа {month}",
                plan_update_template="Правки {service_name}\nНа {month}",
            )
            plan = self.import_max_excel_schedule("Алексей")
            service = self.service()
            note = "Встреча в 9:00\nЗал <А> & {month}"
            preview = schedule_plan.approved_publication_preview(self.registry, service, plan, extra_text=note)
            prefix = f"План Звук\nНа ноябрь 2026\n\n{note}\n\n"
            self.assertTrue(preview.startswith(prefix))
            with self.assertRaisesRegex(ValueError, "предпросмотр"):
                await schedule_plan.publish(
                    self.bot, self.registry, service, plan, 1001, LOG, 4096,
                    approved_only=True, expected_text=preview, extra_text="Другой абзац",
                )
            session.request.assert_not_called()
            self.bot.send_message.assert_not_awaited()

            async def post(current, extra_text, **kwargs):
                return await schedule_plan.publish(
                    self.bot, self.registry, service, current, 1001, LOG, 4096,
                    approved_only=True, extra_text=extra_text, **kwargs,
                )

            sent = await post(plan, note, expected_text=preview)
            telegram = self.bot.send_message.await_args.args[1]
            self.assertIn("Зал &lt;А&gt; &amp; {month}", telegram)
            first = session.request.call_args.kwargs["json"]["text"]
            self.assertTrue(first.startswith(prefix))
            self.assertEqual(first.count("На ноябрь 2026"), 1)
            self.assertEqual(first.count(note), 1)
            self.assertIn("Алексей", first)
            self.assertNotIn("tg://", first)
            session.request.reset_mock()
            repeated = await post(sent, note)
            self.assertTrue(repeated["max_unchanged"])
            session.request.assert_not_called()
            changed = await post(repeated, "Обновлённое время")
            updated = session.request.call_args.kwargs["json"]["text"]
            self.assertTrue(updated.startswith("Правки Звук\nНа ноябрь 2026\n\nОбновлённое время\n\n"))
            self.assertNotIn(note, updated)
            self.assertIn("Обновлённое время", self.bot.edit_message_text.await_args.args[0])

            self.registry.set_readiness_settings(1001, "sound", plan_update_template="Новый заголовок")
            changed = await post(changed, "Обновлённое время")
            self.assertTrue(session.request.call_args.kwargs["json"]["text"].startswith(
                "Новый заголовок\n\nОбновлённое время\n\n",
            ))
            await post(changed, "")
            final = session.request.call_args.kwargs["json"]["text"]
            self.assertTrue(final.startswith("Новый заголовок\n\n🗓"))
            self.assertNotIn("Обновлённое время", final)

        asyncio.run(run())

    def test_manual_footer_reaches_both_channels_and_position_changes_signature(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            plan = self.import_max_excel_schedule("Алексей")
            service = self.service()
            note = "Зал <А> & встреча в 9"
            for after in (True, False, True):
                session.request.reset_mock()
                options = dict(extra_text=note, extra_after=after)
                preview = schedule_plan.approved_publication_preview(self.registry, service, plan, **options)
                plan = await schedule_plan.publish(
                    self.bot, self.registry, service, plan, 1001, LOG, 4096,
                    approved_only=True, expected_text=preview, **options,
                )
                session.request.assert_called_once()
                delivered = session.request.call_args.kwargs["json"]["text"]
                self.assertEqual(delivered.count(note), 1)
                self.assertEqual(delivered.endswith(note), after)
                call = self.bot.edit_message_text.await_args or self.bot.send_message.await_args
                telegram = call.args[0] if self.bot.edit_message_text.await_args else call.args[1]
                self.assertEqual(telegram.endswith("Зал &lt;А&gt; &amp; встреча в 9"), after)
            session.request.reset_mock()
            repeated = await schedule_plan.publish(
                self.bot, self.registry, service, plan, 1001, LOG, 4096, approved_only=True, **options,
            )
            self.assertTrue(repeated["max_unchanged"])
            session.request.assert_not_called()

        asyncio.run(run())

    def test_footer_with_retained_png_delivery(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            client.upload_image = AsyncMock(return_value="image-token")
            self.bot.send_photo = AsyncMock(side_effect=[
                SimpleNamespace(message_id=55), SimpleNamespace(message_id=56),
            ])
            service = {**self.service(), "schedule_publication_switch": "add", "schedule_publication_update": "new"}
            plan = self.import_max_excel_schedule("Алексей")
            image = BytesIO()
            Image.new("RGB", (50, 50)).save(image, format="PNG")
            plan = await schedule_plan.publish(
                self.bot, self.registry, service, plan, 1001, LOG, 4096,
                approved_only=True, mode="png", png_data=image.getvalue(),
            )
            plan["publication_stale"] = True
            session.request.reset_mock()
            note = "Встреча в 9"
            settings = self.registry.get_readiness_settings("sound")
            update = schedule_plan.publication_is_update(self.registry, service, plan)
            caption = schedule_plan.publication_title(service, plan["month"], update, settings, extra_text=note)
            options = dict(extra_text=note, extra_after=True)
            preview = schedule_plan.approved_publication_preview(self.registry, service, plan, **options)
            await schedule_plan.publish(
                self.bot, self.registry, service, plan, 1001, LOG, 4096,
                approved_only=True, mode="text", png_data=image.getvalue(),
                expected_text=preview, expected_png_title=caption, **options,
            )
            self.assertEqual(self.bot.send_photo.await_args.kwargs["caption"], caption)
            telegram = self.bot.send_message.await_args.args[1]
            self.assertTrue(telegram.endswith(note))
            self.assertEqual(telegram.count(note), 1)
            message, photo = [call.kwargs["json"] for call in session.request.call_args_list]
            self.assertEqual(photo["attachments"], [{"type": "image", "payload": {"token": "image-token"}}])
            self.assertEqual(photo["text"], caption)
            text = message["text"]
            self.assertTrue(text.endswith(note))
            self.assertEqual(text.count(note), 1)

        asyncio.run(run())

    def test_manual_png_note_is_checked_and_retries_only_the_failed_channel(self):
        self.check_png_retry("new")

    def test_manual_png_retry_does_not_edit_successful_telegram(self):
        self.check_png_retry("edit")

    def check_png_retry(self, policy):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_photo = AsyncMock(side_effect=[
                SimpleNamespace(message_id=55), SimpleNamespace(message_id=56),
            ])
            client.upload_image = AsyncMock(return_value="image-token")
            self.bot.edit_message_media = AsyncMock()
            service = {**self.service(), "schedule_publication_update": policy}
            settings = self.registry.set_readiness_settings(
                1001, "sound", plan_common_template="Сверьте {month}",
            )
            plan = self.import_max_excel_schedule("Алексей")
            image = BytesIO()
            Image.new("RGB", (50, 50)).save(image, format="PNG")

            async def post(current, note, **kwargs):
                return await schedule_plan.publish(
                    self.bot, self.registry, service, current, 1001, LOG, 4096,
                    approved_only=True, mode="png", png_data=image.getvalue(), extra_text=note, **kwargs,
                )

            title = schedule_plan.publication_title(service, plan["month"], False, settings, extra_text="Встреча в 9")
            with self.assertRaisesRegex(ValueError, "Заголовок изменился"):
                await post(plan, "Встреча в 10", expected_png_title=title)
            session.request.assert_not_called()
            self.bot.send_photo.assert_not_awaited()
            response.status = 400
            sent = await post(plan, "Встреча в 9", expected_png_title=title)
            self.assertTrue(sent["max_failed"])
            self.assertEqual(self.bot.send_photo.await_args.kwargs["caption"], title)
            self.assertTrue(title.endswith("\n\nСверьте ноябрь 2026\n\nВстреча в 9"))
            self.assertEqual(title.count("Сверьте"), 1)
            self.assertEqual(session.request.call_args.kwargs["json"]["text"], title)
            response.status = 200
            retried = await post(sent, "Встреча в 9")
            self.assertFalse(retried["max_failed"])
            self.bot.send_photo.assert_awaited_once()
            self.bot.edit_message_media.assert_not_awaited()
            self.assertEqual(session.request.call_args.kwargs["json"]["text"], title)
            session.request.reset_mock()
            service["schedule_publication_update"] = "new"
            await post(retried, "Встреча в 10")
            self.assertEqual(self.bot.send_photo.await_count, 2)
            session.request.assert_called_once()
            updated = self.bot.send_photo.await_args.kwargs["caption"]
            self.assertTrue(updated.endswith("\n\nСверьте ноябрь 2026\n\nВстреча в 10"))
            self.assertEqual(session.request.call_args.kwargs["json"]["text"], updated)

        asyncio.run(run())

    def test_approval_ignores_manual_note(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            self.registry.set_readiness_settings(1001, "sound", plan_title_template="Заголовок\nПодзаголовок")
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), self.max_schedule_draft(), 1001, LOG, 4096,
                extra_text="Только для ручной отправки",
            )
            for body in (self.bot.send_message.await_args.args[1], session.request.call_args.kwargs["json"]["text"]):
                self.assertNotIn("Только для ручной отправки", body)
                self.assertEqual(body.count("Подзаголовок"), 1)

        asyncio.run(run())

    def test_both_chats_receive_the_approved_png(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            plan = self.import_max_excel_schedule("Алексей")
            self.bot.send_message.reset_mock()
            with self.assertRaisesRegex(ValueError, "предпросмотр"):
                await schedule_plan.publish(
                    self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                    approved_only=True, mode="png",
                )
            session.request.assert_not_called()
            image = BytesIO()
            Image.new("RGB", (50, 50)).save(image, format="PNG")
            png = image.getvalue()
            self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=55))
            client.upload_image = AsyncMock(return_value="image-token")
            result = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                approved_only=True, mode="png", png_data=png,
            )
            self.assertFalse(result["max_failed"])
            self.assertEqual(self.bot.send_photo.await_args.args[1].data, png)
            client.upload_image.assert_awaited_once_with(png)
            session.request.assert_called_once()
            body = session.request.call_args.kwargs["json"]
            self.assertEqual(body["attachments"], [{"type": "image", "payload": {"token": "image-token"}}])
            self.assertEqual(body["text"], self.bot.send_photo.await_args.kwargs["caption"])

            from bot.replacement import assign_replacement
            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", "Алексей", {"name": "Новый участник"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            notice = session.request.call_args.kwargs["json"]
            self.assertNotIn("attachments", notice)
            self.assertIn("→ Новый участник", notice["text"])

        asyncio.run(run())

    def test_max_image_retry_reuses_uploaded_token_after_restart(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            with self.registry._connection() as db:
                db.execute("UPDATE services SET group_chat_id=NULL WHERE id='sound'")
            plan = self.import_max_excel_schedule("Алексей")
            png = BytesIO()
            Image.new("RGB", (8000, 10)).save(png, format="PNG")
            response.json.side_effect = [
                {"url": "https://iu.oneme.ru/uploadImage?example=1"},
                {"code": "attachment.not.ready"},
            ]
            upload = session.post.return_value.__aenter__.return_value
            upload.status = 200
            async def accept_upload(**kwargs):
                response.status = 400
                return {"photos": {"photo": {"token": "persisted-token"}}}
            upload.json = AsyncMock(side_effect=accept_upload)
            self.assertIn("png", schedule_plan.PUBLICATION_FORMATS)
            result = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                approved_only=True, mode="png", png_data=png.getvalue(),
            )
            self.assertTrue(result["max_failed"])
            form = session.post.call_args.kwargs["data"]
            with Image.open(BytesIO(form._fields[0][2])) as image:
                self.assertEqual(image.width, 7680)
            item, = self.registry.pending_max_messages()
            self.assertEqual(item["image_token"], "persisted-token")
            fresh, second_session, _ = mock_max()
            self.assertTrue(await fresh.deliver(self.registry, LOG))
            second_session.post.assert_not_called()
            self.assertEqual(second_session.request.call_args.kwargs["json"]["attachments"],
                             [{"type": "image", "payload": {"token": "persisted-token"}}])
            self.assertIsNone(self.registry.max_image_data(item["id"]))
            self.assertFalse(self.registry.pending_max_messages())

        asyncio.run(run())

    def test_rejected_max_png_is_retained_only_for_latest_publication(self):
        from bot.service_registry import MaxSchedulePublication

        chat = -9001
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(1001, "sound"), chat, "Команда",
        )

        def enqueue(signature, month="2026-11"):
            with self.registry._connection() as db:
                return self.registry._record_max_schedule(
                    db, "sound", month,
                    MaxSchedulePublication(chat, signature, None, {}, ["График"], image=b"png"),
                )

        other = enqueue("other", month="2026-12")
        self.registry.reject_max_message(other)
        first = enqueue("first")
        self.registry.reject_max_message(first)
        self.assertEqual(self.registry.max_image_data(first), b"png")
        second = enqueue("second")
        self.assertIsNone(self.registry.max_image_data(first))
        third = enqueue("third")
        self.assertEqual(self.registry.max_image_data(second), b"png")
        self.registry.reject_max_message(second)
        self.assertIsNone(self.registry.max_image_data(second))
        self.assertEqual(self.registry.max_image_data(third), b"png")
        self.assertEqual(self.registry.max_image_data(other), b"png")
        fourth = enqueue("fourth")
        self.registry.redeem_max_link_code(
            self.registry.issue_max_link_code(1001, "sound"), -9002, "Другой чат",
        )
        pending = self.registry.pending_max_link(1001, "sound")
        self.registry.confirm_max_link(1001, "sound", pending["digest"][:12])
        self.assertIsNone(self.registry.max_image_data(third))
        self.assertEqual(self.registry.max_image_data(fourth), b"png")

    def test_new_approval_rechecks_enabled_tasks_before_queuing_max(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            draft = self.max_schedule_draft()
            original = self.bot.send_message.return_value

            async def disable_during_send(*args, **kwargs):
                self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
                return original

            with unittest.mock.patch.object(self.bot.send_message, "side_effect", disable_during_send):
                result = await schedule_plan.publish(
                    self.bot, self.registry, self.service(), draft, 1001, LOG, 4096,
                )

            self.assertTrue(result["telegram_sent"])
            self.assertTrue(result["max_failed"])
            self.assertIsNotNone(self.registry.get_schedule_plan("sound", "2026-11")["approved"])
            session.request.assert_not_called()

        asyncio.run(run())

    def test_max_publication_rechecks_replacement_after_telegram_send(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            plan = self.import_max_excel_schedule("Алексей")
            message = self.bot.send_message.return_value

            async def replace_during_send(*args, **kwargs):
                self.registry.set_replacement(
                    "sound", "2026-11-01", "звук", "Алексей", "Борис", None, "", "admin", 1001,
                )
                return message

            with unittest.mock.patch.object(self.bot.send_message, "side_effect", replace_during_send):
                result = await schedule_plan.publish(
                    self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                    approved_only=True,
                )
            self.assertTrue(result["telegram_sent"])
            self.assertTrue(result["max_failed"])
            self.assertTrue(self.registry.get_schedule_plan("sound", "2026-11")["message_ids"])
            session.request.assert_not_called()

        asyncio.run(run())

    def test_retry_after_rebinding_max_keeps_the_telegram_publication(self):
        self.check_rebind_during_publication(self.bot.send_message)

    def test_retry_after_rebinding_during_pin_keeps_the_telegram_publication(self):
        self.check_rebind_during_publication(self.bot.pin_chat_message)

    def check_rebind_during_publication(self, telegram_operation):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            plan = self.max_schedule_draft()
            original = self.bot.send_message.return_value

            async def rebind(*args, **kwargs):
                self.registry.redeem_max_link_code(
                    self.registry.issue_max_link_code(1001, "sound"), -9002, "Другой чат",
                )
                pending = self.registry.pending_max_link(1001, "sound")
                self.registry.confirm_max_link(1001, "sound", pending["digest"][:12])
                return original

            with unittest.mock.patch.object(telegram_operation, "side_effect", rebind):
                first = await schedule_plan.publish(
                    self.bot, self.registry, {**self.service(), "schedule_publication_update": "new"},
                    plan, 1001, LOG, 4096,
                )
            self.assertTrue(first["telegram_sent"])
            self.assertTrue(first["max_failed"])

            retry = await schedule_plan.publish(
                self.bot, self.registry, {**self.service(), "schedule_publication_update": "new"},
                first, 1001, LOG, 4096, approved_only=True,
            )
            self.assertFalse(retry["max_failed"])
            self.bot.send_message.assert_awaited_once()
            self.assertEqual(session.request.call_args.kwargs["params"]["chat_id"], "-9002")
            self.assertIn("График", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_rebinding_after_failed_post_with_pending_replacement_retries_only_max(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            response.status = 503
            service = {**self.service(), "schedule_publication_update": "new"}
            result = await schedule_plan.publish(
                self.bot, self.registry, service, self.max_schedule_draft(), 1001, LOG, 4096,
            )
            self.assertTrue(result["max_failed"])
            queued, errors = [], []
            self.registry.set_replacement(
                "sound", result["dates"][0], "звук", "Алексей", "Глеб", None, "", "admin", 1001,
                on_max_error=errors.append, on_max_queued=queued.append,
            )
            self.assertEqual(errors, [])
            self.assertEqual(len(queued), 1)
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9002, "Другой чат",
            )
            pending = self.registry.pending_max_link(1001, "sound")
            self.registry.confirm_max_link(1001, "sound", pending["digest"][:12])
            self.assertTrue(self.registry.max_schedule_failed_after_telegram(
                "sound", result["month"], result["telegram_publication_signature"],
            ))
            self.bot.send_message.reset_mock()
            session.request.reset_mock()
            response.status = 200
            retry = await schedule_plan.publish(
                self.bot, self.registry, {**self.service(), "schedule_publication_update": "new"},
                result, 1001, LOG, 4096, approved_only=True,
            )
            self.assertFalse(retry["max_failed"])
            self.bot.send_message.assert_not_awaited()
            self.assertIn("Глеб", session.request.call_args.kwargs["json"]["text"])

        asyncio.run(run())

    def test_schedule_queue_collision_rolls_back_max_baseline(self):
        from tests.test_max_api import mock_max

        async def run():
            client, _, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            first = self.import_max_excel_schedule("Алексей")
            with unittest.mock.patch("bot.service_registry.secrets.token_hex", return_value="fixed"):
                await schedule_plan.publish(
                    self.bot, self.registry, self.service(), first, 1001, LOG, 4096, approved_only=True,
                )
                baseline = self.registry.max_schedule_publication("sound", first["month"])
                changed = self.import_max_excel_schedule("Борис")
                with self.assertLogs("bot.service_registry", level="ERROR"):
                    failed = await schedule_plan.publish(
                        self.bot, self.registry, self.service(), changed, 1001, LOG, 4096, approved_only=True,
                    )
            self.assertTrue(failed["max_failed"])
            self.assertEqual(self.registry.max_schedule_publication("sound", first["month"]), baseline)

        asyncio.run(run())

    def test_max_queue_failure_keeps_successful_telegram_publication(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            plan = self.import_max_excel_schedule("Алексей")
            service = {**self.service(), "schedule_publication_update": "new"}
            with unittest.mock.patch.object(
                self.registry, "_queue_max_message", side_effect=OSError("очередь недоступна"),
            ):
                result = await schedule_plan.publish(
                    self.bot, self.registry, service, plan, 1001, LOG, 4096,
                    approved_only=True,
                )
            saved = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertTrue(result["telegram_sent"])
            self.assertTrue(result["max_failed"])
            self.assertTrue(saved["message_ids"])
            self.assertIsNone(self.registry.max_schedule_publication("sound", "2026-11"))
            retry = await schedule_plan.publish(
                self.bot, self.registry, service, saved, 1001, LOG, 4096, approved_only=True,
            )
            self.assertFalse(retry["max_failed"])
            self.bot.send_message.assert_awaited_once()
            session.request.assert_called_once()

        asyncio.run(run())

    def test_max_reapproval_of_same_version_after_cancellation_does_not_send_duplicate(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            plan = self.max_schedule_draft()
            await schedule_plan.publish(self.bot, self.registry, self.service(), plan, 1001, LOG, 4096)
            session.request.reset_mock()
            self.registry.cancel_schedule_approval("sound", "2026-11")
            draft = self.registry.get_schedule_plan("sound", "2026-11")

            result = await schedule_plan.publish(
                self.bot, self.registry, self.service(), draft, 1001, LOG, 4096,
            )

            self.assertTrue(result["max_unchanged"])
            session.request.assert_not_called()

        asyncio.run(run())

    def test_max_excel_reimport_publishes_cancellation_of_replacement(self):
        from bot.replacement import assign_replacement
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            plan = self.import_max_excel_schedule("Алексей")
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096, approved_only=True,
            )
            self.assertTrue(await assign_replacement(
                self.bot, self.registry, self.service(), date(2026, 11, 1),
                "звук", "Алексей", {"name": "Борис"}, source="admin", actor_id=1001,
                admin_actor_id=1001, logger=LOG, report_limit=4096,
            ))
            self.assertIn("Алексей → Борис", session.request.call_args.kwargs["json"]["text"])
            session.request.reset_mock()

            plan = self.import_max_excel_schedule("Алексей")
            self.assertEqual(self.registry.list_replacements("sound", "2026-11-01"), [])
            result = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096, approved_only=True,
            )
            self.assertFalse(result["max_unchanged"])
            session.request.assert_called_once()
            text = session.request.call_args.kwargs["json"]["text"]
            self.assertIn("График на ноябрь 2026 обновлён", text)
            self.assertIn("Борис → Алексей", text)
            self.assertIn("Алексей", text.partition("Борис → Алексей")[0])

        asyncio.run(run())

    def test_max_binding_preserves_manual_telegram_publication_recovery(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            plan = self.max_schedule_draft()
            published = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            )
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            self.bot.send_message.return_value = SimpleNamespace(message_id=21)
            self.bot.edit_message_text.side_effect = TelegramBadRequest(
                method=unittest.mock.MagicMock(), message="Bad Request: message to edit not found",
            )
            recovered = await schedule_plan.publish(
                self.bot, self.registry, self.service(), published, 1001, LOG, 4096,
                approved_only=True,
            )
            self.assertEqual(recovered["message_ids"], [21])
            self.bot.send_message.assert_awaited_once()
            self.bot.pin_chat_message.assert_awaited_with(-1005555, 21, disable_notification=True)
            session.request.assert_not_called()

        asyncio.run(run())

    def test_sending_approved_schedule_twice_retries_only_max(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            draft = self.max_schedule_draft()
            plan = self.registry.approve_schedule_plan(
                1001, "sound", draft["month"], draft["slots"], chat_id=None, message_id=None,
            )
            service = {**self.service(), "schedule_publication_update": "new"}
            response.status = 503
            first = await schedule_plan.publish(
                self.bot, self.registry, service, plan, 1001, LOG, 4096, approved_only=True,
            )
            self.assertTrue(first["telegram_sent"])
            self.assertTrue(first["max_failed"])
            self.assertEqual(first["message_ids"], [11])
            response.status = 200
            retry = await schedule_plan.publish(
                self.bot, self.registry, service, first, 1001, LOG, 4096, approved_only=True,
            )
            self.assertTrue(retry["telegram_sent"])
            self.assertFalse(retry["max_failed"])
            self.assertEqual(retry["message_ids"], [11])
            self.bot.send_message.assert_awaited_once()
            self.assertEqual(session.request.call_count, 2)

            await schedule_plan.publish(
                self.bot, self.registry, service, retry, 1001, LOG, 4096, approved_only=True,
            )
            self.assertEqual(self.bot.send_message.await_count, 2)
            self.assertEqual(session.request.call_count, 2)

        asyncio.run(run())

    def test_legacy_max_retry_preserves_default_signature_but_sends_changed_heading_and_note(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            service = self.service()
            self.registry.set_readiness_settings(1001, "sound", plan_common_template="Сверьте даты")
            plan = self.import_max_excel_schedule("Алексей")

            async def post(current, note=""):
                preview = schedule_plan.approved_publication_preview(
                    self.registry, service, current, extra_text=note,
                )
                return await schedule_plan.publish(
                    self.bot, self.registry, service, current, 1001, LOG, 4096,
                    approved_only=True, expected_text=preview, extra_text=note,
                )

            # MAX used the schedule version, common paragraph and body without the heading.
            version, _ = schedule_plan.max_schedule_version(
                self.registry, schedule_plan.visible_schedule(self.registry, plan), self.people(),
            )
            preview = schedule_plan.approved_publication_preview(self.registry, service, plan)
            body = preview.split("\n\nСверьте даты\n", 1)[1]
            legacy_signature = (
                version + ":common:" + hashlib.sha256("Сверьте даты".encode()).hexdigest()
                + ":text:" + hashlib.sha256(body.strip().encode()).hexdigest()
            )
            self.bot.send_message.side_effect = OSError("Telegram offline")
            first = await post(plan)
            self.assertTrue(first["telegram_failed"])
            self.assertFalse(first["max_failed"])
            signature = self.registry.max_schedule_publication("sound", plan["month"])["signature"]
            self.assertEqual(signature, legacy_signature)
            self.bot.send_message.side_effect = None
            recovered = await post(first)
            self.assertFalse(recovered["telegram_failed"])
            self.assertTrue(recovered["max_unchanged"])
            self.assertEqual(session.request.call_count, 1)

            self.registry.set_readiness_settings(1001, "sound", plan_update_template="Новый заголовок")
            changed = await post(recovered)
            self.assertEqual(session.request.call_count, 2)
            self.assertTrue(session.request.call_args.kwargs["json"]["text"].startswith(
                "Новый заголовок\n\nСверьте даты\n\n",
            ))
            await post(changed, "Начало в 9")
            self.assertEqual(session.request.call_count, 3)
            self.assertTrue(session.request.call_args.kwargs["json"]["text"].startswith(
                "Новый заголовок\n\nСверьте даты\n\nНачало в 9\n\n",
            ))

        asyncio.run(run())

    def test_max_retry_skips_successful_edit_but_respects_template_and_format_changes(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            self.bot.edit_message_media = AsyncMock()
            self.bot.send_photo = AsyncMock()
            client.upload_image = AsyncMock(return_value="image-token")
            service = {**self.service(), "schedule_publication_update": "edit"}
            self.registry.set_readiness_settings(
                1001, "sound", plan_title_template="График\nПервый пост",
                plan_update_template="График\nОбновление", plan_common_template="Общий текст",
            )

            async def post(plan, **kwargs):
                return await schedule_plan.publish(
                    self.bot, self.registry, service, plan, 1001, LOG, 4096, approved_only=True, **kwargs,
                )

            response.status = 400
            # Before one-off notes, Telegram recorded the pair of rendered headings.
            legacy = ["График\nПервый пост\n\nОбщий текст", "График\nОбновление\n\nОбщий текст"]
            legacy_signature = ":title:" + hashlib.sha256(json.dumps(legacy).encode()).hexdigest()
            with unittest.mock.patch.object(
                schedule_plan, "_publication_title_signature", return_value=legacy_signature,
            ):
                first = await post(self.import_max_excel_schedule("Алексей"))
            self.assertTrue(first["max_failed"])
            retry = await post(first)
            self.assertTrue(retry["max_failed"])
            self.assertEqual(session.request.call_count, 2)
            self.bot.send_message.assert_awaited_once()
            self.bot.edit_message_text.assert_not_awaited()

            edited = await post(retry, extra_text="Уточнение")
            self.bot.edit_message_text.assert_awaited_once()
            self.assertIn("Общий текст\n\nУточнение", self.bot.edit_message_text.await_args.args[0])
            self.assertIn("Общий текст\n\nУточнение", session.request.call_args.kwargs["json"]["text"])
            self.registry.set_readiness_settings(1001, "sound", plan_update_template="Другой заголовок")
            edited = await post(edited, extra_text="Уточнение")
            self.assertEqual(self.bot.edit_message_text.await_count, 2)
            self.assertIn("Другой заголовок", self.bot.edit_message_text.await_args.args[0])
            self.registry.set_readiness_settings(1001, "sound", plan_common_template="Другой абзац")
            edited = await post(edited, extra_text="Уточнение")
            self.assertEqual(self.bot.edit_message_text.await_count, 3)
            self.assertIn("Другой абзац", self.bot.edit_message_text.await_args.args[0])

            image = BytesIO()
            Image.new("RGB", (50, 50)).save(image, format="PNG")
            png = {"mode": "png", "png_data": image.getvalue()}
            changed = await post(edited, **png)
            self.assertTrue(changed["max_failed"])
            self.bot.edit_message_media.assert_awaited_once()
            response.status = 200
            recovered = await post(changed, **png)
            self.assertFalse(recovered["max_failed"])
            self.bot.edit_message_media.assert_awaited_once()
            self.bot.send_photo.assert_not_awaited()

        asyncio.run(run())

    def test_republishing_resumes_rejected_max_schedule_after_confirmed_part(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.bot.send_message.reset_mock()
            request = session.request.return_value
            sent_parts = []

            def respond(method, url, *, json, **kwargs):
                sent_parts.append(json["text"])
                response.status = 400 if len(sent_parts) == 2 else 200
                return request

            session.request.side_effect = respond
            with unittest.mock.patch("bot.max_api.message_parts", return_value=["Часть 1", "Часть 2"]):
                published = await schedule_plan.publish(
                    self.bot, self.registry, self.service(), self.max_schedule_draft(), 1001, LOG, 4096,
                )
            self.assertTrue(published["max_failed"])
            self.assertTrue(await client.deliver(self.registry, LOG))
            self.assertEqual(sent_parts, ["Часть 1", "Часть 2"])
            retried = await schedule_plan.publish(
                self.bot, self.registry, self.service(), published, 1001, LOG, 4096,
            )
            self.assertFalse(retried["max_failed"])
            self.assertEqual(sent_parts, ["Часть 1", "Часть 2", "Часть 2"])
            self.bot.send_message.assert_awaited_once()

        asyncio.run(run())

    def test_new_poll_preserves_retry_for_the_approved_schedule(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, response = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(
                self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда",
            )
            await client.deliver(self.registry, LOG)
            response.status = 503
            plan = self.max_schedule_draft()
            published = await schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            )
            self.assertTrue(published["max_failed"])
            self.assertTrue(self.registry.pending_max_messages())
            self.registry.move_readiness_run(self.run["id"], "2026-11#old")
            self.bot.send_poll.return_value = SimpleNamespace(
                message_id=13, poll=SimpleNamespace(id="new-poll"),
            )
            await readiness.launch_run(
                self.bot, self.registry, self.service(), 2026, 11,
                datetime(2026, 10, 23, 20, 0, tzinfo=TZ), TZ, LOG, 4096,
            )
            self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["approved"], published["approved"])
            self.assertTrue(self.registry.pending_max_messages())
            response.status = 200
            session.request.reset_mock()
            self.assertTrue(await client.deliver(self.registry, LOG))
            session.request.assert_called()
            self.assertFalse(self.registry.pending_max_messages())

        asyncio.run(run())

    def test_prepare_draft_keeps_task_day_snapshot_during_calculation(self):
        real_summarize = readiness.summarize
        seen = {}

        def summarize_after_change(registry, run, **kwargs):
            self.registry.set_service_task_day(1001, "sound", "сборка", -4)
            seen["catalog"] = kwargs["catalog"]
            return real_summarize(registry, run, **kwargs)

        with unittest.mock.patch(
            "bot.schedule_plan.summarize", side_effect=summarize_after_change
        ):
            plan = asyncio.run(schedule_plan.build_draft(
                self.registry, self.run, None, LOG
            ))

        original = next(t for t in seen["catalog"] if t["name"] == "сборка")
        saved = next(t for t in plan["tasks"] if t["name"] == "сборка")
        current = next(
            t for t in self.registry.plan_tasks("sound") if t["name"] == "сборка"
        )
        self.assertIsNone(original["day"])
        self.assertIsNone(saved["day"])
        self.assertEqual(current["day"], -4)

    def test_bulk_save_rejects_removed_candidate_but_keeps_existing_slots(self):
        plan = self.draft()
        slots = {
            day: {task: list(people) for task, people in tasks.items()}
            for day, tasks in plan["slots"].items()
        }
        for tasks in slots.values():
            for people in tasks.values():
                people[:] = [person for person in people if person != "Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.registry.remove_service_member(1001, "sound", "Борис")
        proposed = {
            day: {task: list(people) for task, people in tasks.items()}
            for day, tasks in plan["slots"].items()
        }
        proposed[plan["dates"][0]]["звук"].append("Борис")
        with self.assertRaisesRegex(ValueError, "Состав или задачи участников"):
            self.registry.set_schedule_slots(
                1001, "sound", "2026-11", proposed, validate_new_people=True
            )
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11")["slots"],
            plan["slots"],
        )

    def test_outside_poll_answers_render_in_progress_and_plan(self):
        with closing(sqlite3.connect(self.registry.path)) as connection, connection:
            connection.execute(
                "UPDATE readiness_runs SET status = 'open' WHERE id = ?", (self.run["id"],),
            )
        record = self.registry.record_readiness_answer
        record("poll-1", 7001, "", "Вне состава 1", [
            readiness.option_key("2026-11-01", "звук"),
        ])
        record("poll-1", 7002, "", "Вне состава 2", [readiness.AVAILABLE_ALL])
        record("poll-1", 7003, "", "Вне состава 3", [readiness.UNAVAILABLE_ALL])
        record("poll-1", 7004, "", "Вне состава 4", [])
        self.registry.close_readiness_run(self.run["id"])
        plan = self.draft()
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                run = {**self.run, "reverse_poll": reverse}
                summary = readiness.summarize(self.registry, run, with_plan=False)
                progress = readiness.progress_text("ЗВУК", run, summary, TZ)
                forecast = schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
                for text in (progress, forecast):
                    self.assertIn(
                        ("недоступен: " if reverse else "") + "01 — звук", text,
                    )
                    self.assertIn("Вне состава 2 (в любые даты)", text)
                    self.assertIn("Вне состава 3 (не сможет)", text)
                    self.assertIn("Вне состава 4 (не сможет)", text)

    def test_import_checks_content_revision_inside_transaction(self):
        plan = self.draft()
        version = self.registry.schedule_plan_version(plan)
        slots = {day: dict(tasks) for day, tasks in plan["slots"].items()}
        changed = {day: {} for day in plan["dates"]}
        with unittest.mock.patch(
            "bot.service_registry._utc_now", return_value=plan["updated_at"]
        ):
            self.registry.set_schedule_slots(1001, "sound", "2026-11", changed)
        current = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(current["updated_at"], plan["updated_at"])
        self.assertNotEqual(self.registry.schedule_plan_version(current), version)
        with self.assertRaisesRegex(ValueError, "изменился после предпросмотра"):
            self.registry.import_excel_plan(
                1001, "sound", "2026-11", dates=plan["dates"],
                tasks=plan["tasks"], slots=slots, days={},
                expected_version=version,
            )
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11")["slots"], changed
        )
        saved = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=plan["dates"],
            tasks=plan["tasks"], slots=slots, days={},
            expected_version=self.registry.schedule_plan_version(current),
        )
        self.assertEqual(saved["approved"], slots)

    def test_last_served_from_excel_and_approved_plan(self):
        loader = AsyncMock(return_value=[
            event(date(2026, 10, 18), ("звук", "Алексей")),
            event(date(2026, 10, 25), ("звук", "алексей"), ("сборка", "Глеб")),
            event(date(2026, 11, 1), ("звук", "Борис")),
        ])
        served, note = asyncio.run(schedule_plan.last_served(
            self.registry, "sound", 2026, 11, self.people(), loader, LOG,
        ))
        self.assertIsNone(note)
        self.assertEqual(served, {"Алексей": "2026-10-25", "Глеб": "2026-10-25"})
        # Утверждённый график прошлого месяца главнее Excel.
        self.registry.save_schedule_draft(
            "sound", "2026-10", run_id=None, dates=["2026-10-18"],
            tasks=[], slots={"2026-10-18": {"звук": ["Борис"]}}, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-10", {"2026-10-18": {"звук": ["Борис"]}},
            chat_id=None, message_id=None,
        )
        served, _ = asyncio.run(schedule_plan.last_served(
            self.registry, "sound", 2026, 11, self.people(), loader, LOG,
        ))
        self.assertEqual(served, {"Борис": "2026-10-18"})
        # Служил не в воскресенье (разовый день пт) — интервал от пятницы.
        self.registry.set_schedule_day(
            1001, "sound", "2026-10", "2026-10-18", "Борис", -2
        )
        plan = self.registry.get_schedule_plan("sound", "2026-10")
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-10", plan["slots"], chat_id=None,
            message_id=None, days=plan["days"],
            served_offsets=schedule_plan.served_offsets(plan, self.people()),
        )
        # Утверждён до снимка (snapshot NULL) — разовый день из approved_days.
        with closing(sqlite3.connect(self.registry.path)) as connection:
            connection.execute(
                "UPDATE schedule_plans SET served_offsets_json = NULL "
                "WHERE month = '2026-10'"
            )
            connection.commit()
        legacy, _ = asyncio.run(schedule_plan.last_served(
            self.registry, "sound", 2026, 11, self.people(), loader, LOG,
        ))
        self.assertEqual(legacy, {"Борис": "2026-10-16"})
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-10", plan["slots"], chat_id=None,
            message_id=None, days=plan["days"],
            served_offsets=schedule_plan.served_offsets(plan, self.people()),
        )
        # Личный день меняют потом — прошлое служение остаётся в пятницу.
        self.registry.set_service_member_day(1001, "sound", "Борис", -5)
        served, _ = asyncio.run(schedule_plan.last_served(
            self.registry, "sound", 2026, 11, self.people(), loader, LOG,
        ))
        self.assertEqual(served, {"Борис": "2026-10-16"})

    def test_last_served_failure_is_noted(self):
        loader = AsyncMock(side_effect=OSError("disk"))
        served, note = asyncio.run(schedule_plan.last_served(
            self.registry, "sound", 2026, 11, self.people(), loader, LOG,
        ))
        self.assertEqual(served, {})
        self.assertIn("не учтён", note)

    def test_previous_month_pushes_person_later(self):
        # Алексей служил 25.10 — 01.11 ставится в последнюю очередь.
        loader = AsyncMock(return_value=[
            event(date(2026, 10, 25), ("звук", "Алексей")),
        ])
        plan = self.draft(loader)
        self.assertEqual(plan["slots"]["2026-11-01"]["звук"], ["Борис"])
        self.assertEqual(plan["last_served"], {"Алексей": "2026-10-25"})

    def test_draft_edit_approve_and_recalculate(self):
        plan = self.draft()
        self.assertEqual(plan["run_id"], self.run["id"])
        self.assertIsNone(plan["approved"])
        self.assertTrue(plan["dirty"])
        self.assertEqual(
            [task["name"] for task in plan["tasks"]], ["звук", "сборка"]
        )
        # ensure_plan не пересчитывает сохранённый график того же опроса.
        slots = plan["slots"]
        slots["2026-11-15"]["сборка"] = ["Дмитрий"]
        edited = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertEqual(edited["edited"], 1)
        again = asyncio.run(
            schedule_plan.ensure_plan(self.registry, self.run, None, LOG)
        )
        self.assertEqual(again["slots"]["2026-11-15"]["сборка"], ["Дмитрий"])
        with self.assertRaises(PermissionError):
            self.registry.set_schedule_slots(9999, "sound", "2026-11", slots)

        approved = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), again, 1001, LOG, 4096,
        ))
        self.assertFalse(approved["dirty"])
        self.assertEqual(approved["message_id"], 11)
        chat, text = self.bot.send_message.await_args.args[:2]
        self.assertEqual(chat, -1005555)
        self.assertIn("График Звук на ноябрь 2026 утверждён", text)
        self.assertIn('href="tg://user?id=501"', text)

        # Правка после утверждения — закреплённый график правится,
        # под ним список изменений.
        slots = approved["slots"]
        slots["2026-11-15"]["сборка"] = ["Глеб"]
        changed = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertTrue(changed["dirty"])
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        text = self.bot.edit_message_text.await_args.args[0]
        self.assertIn("обновлён", text)
        self.assertIn("15.11 «сборка»: Дмитрий → ", text)

        # Пересчёт сбрасывает правки, утверждённая копия остаётся.
        recalculated = self.draft()
        self.assertEqual(recalculated["edited"], 0)
        self.assertEqual(
            recalculated["approved"]["2026-11-15"]["сборка"], ["Глеб"]
        )

    def test_guarded_text_keeps_latest_change_missing_from_cumulative_summary(self):
        plan = self.draft()
        first = {"2026-11-01": {"звук": ["Алексей"]}, "2026-11-08": {"звук": ["Борис"]}}
        previous = {**first, "2026-11-01": {"звук": ["Борис"]}}
        plan = {**plan, "baseline": {"slots": first, "days": {}}, "approved": previous,
                "slots": first, "days": {}, "approved_days": {}}
        people = self.people()
        text = schedule_plan.publication_text(self.service(), plan, people)
        # Обоих уже упомянули в новом графике, но возврата к первой версии в сводке нет.
        self.assertIn("01.11", text)
        self.assertNotIn("Борис → Алексей", plain_text(text))
        notice = schedule_plan.update_notice(self.service(), plan, people, replacement_text=text)
        self.assertIn("Борис → Алексей", plain_text(notice))

    def test_publication_pinned_edited_and_answered(self):
        """Решение 17, 5б: первая публикация закрепляется, обновление
        правит её (под графиком — все изменения месяца) и отвечает на неё
        только новыми изменениями; не правится — новая и закреплённая."""
        from aiogram.exceptions import TelegramBadRequest

        plan = self.draft()
        plan["slots"]["2026-11-01"] = {"звук": ["Алексей"], "сборка": []}
        plan["slots"]["2026-11-08"] = {"звук": ["Борис"], "сборка": []}
        plan = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", plan["slots"]
        )
        for task in ("звук", "сборка"):
            self.registry.set_service_task_schedule_label(1001, "sound", task, True)
        first = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertTrue(first["pinned"])
        self.bot.pin_chat_message.assert_awaited_once_with(
            -1005555, 11, disable_notification=True,
        )
        self.assertEqual(first["message_ids"], [11])
        self.assertEqual(
            first["baseline"]["slots"]["2026-11-01"]["звук"], ["Алексей"]
        )
        text = self.bot.send_message.await_args.args[1]
        # Каждый человек — на своей строке.
        self.assertIn("🎚️ звук\n    • ", text)
        self.assertIn("🧰 сборка: —", text)

        # Первое обновление: 01.11 Борис вместо Алексея.
        self.bot.send_message.reset_mock()
        slots = first["slots"]
        slots["2026-11-01"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        second = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        edit = self.bot.edit_message_text.await_args
        self.assertEqual(
            (edit.kwargs["chat_id"], edit.kwargs["message_id"]),
            (-1005555, 11),
        )
        self.assertIn("Изменения:\n• 01.11 «звук»: Алексей → Борис",
                      edit.args[0])
        # Ответ на закреплённый — с упоминанием, правка не уведомляет.
        reply = self.bot.send_message.await_args
        self.assertEqual(reply.kwargs["reply_parameters"].message_id, 11)
        self.assertIn("01.11 «звук»: ", reply.args[1])
        self.assertIn('href="tg://user?id=502"', reply.args[1])
        # Закрепляется и при правке (вдруг права дали позже).
        self.assertEqual(self.bot.pin_chat_message.await_count, 2)
        self.assertEqual(second["message_ids"], [11])

        # Второе обновление: в закреплённом — оба изменения, в ответе —
        # только новое.
        self.bot.send_message.reset_mock()
        slots = second["slots"]
        slots["2026-11-08"]["звук"] = ["Алексей"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        third = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        pinned_text = self.bot.edit_message_text.await_args.args[0]
        self.assertIn("• 01.11 «звук»: Алексей → Борис", pinned_text)
        self.assertIn("• 08.11 «звук»: Борис → Алексей", pinned_text)
        reply_text = self.bot.send_message.await_args.args[1]
        self.assertIn("08.11", reply_text)
        self.assertNotIn("01.11", reply_text)

        # Закреплённое удалено — новая публикация, закреплённая; прежняя
        # откреплена; изменения — всё ещё от первой публикации.
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=21)
        self.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=unittest.mock.MagicMock(),
            message="Bad Request: message to edit not found",
        )
        slots = third["slots"]
        slots["2026-11-22"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        fourth = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.assertEqual(fourth["message_ids"], [21])
        self.bot.pin_chat_message.assert_awaited_with(
            -1005555, 21, disable_notification=True,
        )
        # Прежняя публикация удалена; не удаляется — откреплена.
        self.bot.delete_message.assert_awaited_with(-1005555, 11)
        self.bot.unpin_chat_message.assert_not_awaited()
        # Новое сообщение само уведомляет — ответа нет, оно одно.
        self.assertEqual(self.bot.send_message.await_count, 1)
        text = self.bot.send_message.await_args.args[1]
        self.assertIn("• 01.11 «звук»: Алексей → Борис", text)
        self.assertIn("• 22.11 «звук»: никого → Борис", text)

        # Закрепить нельзя (нет права) — график всё равно утверждён.
        self.bot.pin_chat_message.side_effect = RuntimeError("no rights")
        # Публикации нет — следующая уходит новой.
        with closing(sqlite3.connect(self.registry.path)) as connection:
            connection.execute(
                "UPDATE schedule_plans SET message_ids_json = NULL, "
                "message_id = NULL WHERE month = '2026-11'"
            )
            connection.commit()
        slots = fourth["slots"]
        slots["2026-11-29"]["звук"] = ["Алексей"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        fifth = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.assertFalse(fifth["pinned"])
        self.assertFalse(fifth["dirty"])

        self.registry.set_schedule_publication_show_changes(1001, "sound", False)
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        self.bot.edit_message_text.side_effect = None
        slots = fifth["slots"]
        slots["2026-11-29"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        sixth = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.assertFalse(sixth["dirty"])
        self.bot.edit_message_text.assert_awaited_once()
        self.assertNotIn("Изменения:", self.bot.edit_message_text.await_args.args[0])
        self.bot.send_message.assert_not_awaited()

    def test_failed_save_keeps_previous_publication(self):
        """Утверждение не сохранилось — прежняя публикация не удаляется:
        в базе ещё её id."""
        from aiogram.exceptions import TelegramBadRequest

        plan = self.draft()
        first = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        slots = first["slots"]
        slots["2026-11-29"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        self.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=unittest.mock.MagicMock(),
            message="Bad Request: message to edit not found",
        )
        self.bot.send_message.return_value = SimpleNamespace(message_id=21)
        with unittest.mock.patch.object(
            self.registry, "approve_schedule_plan",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            with self.assertRaises(schedule_plan.PublishedNotSaved):
                asyncio.run(schedule_plan.publish(
                    self.bot, self.registry, self.service(), changed, 1001,
                    LOG, 4096,
                ))
        self.bot.delete_message.assert_not_awaited()
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11")["message_ids"],
            [11],
        )

    @unittest.mock.patch(
        "bot.service_registry._current_month", return_value="2026-10"
    )
    def test_days_change_stays_in_pinned_and_unsent_reply_reported(self, _m):
        plan = self.draft()
        first = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        # Сменились дни служения — строка в закреплённом.
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=1)
        changed = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertTrue(changed["republish"])
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        # Следующая правка людей — строка о днях не пропадает, хотя
        # republish уже сброшен; ответ не ушёл — текст админу.
        slots = self.registry.get_schedule_plan("sound", "2026-11")["slots"]
        slots["2026-11-29"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        self.assertFalse(changed["republish"])
        self.bot.send_message.side_effect = RuntimeError("network")
        third = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        pinned_text = self.bot.edit_message_text.await_args.args[0]
        self.assertIn("• Изменены дни служения", pinned_text)
        self.assertIn("29.11 «звук»: никого → Борис", pinned_text)
        self.assertIn("29.11 «звук»: никого → Борис", third["unsent_notice"])
        self.assertNotIn("\x00", third["unsent_notice"])
        self.assertNotIn("Изменены дни", third["unsent_notice"])
        self.assertEqual(first["message_ids"], third["message_ids"])

    def test_new_poll_keeps_approval_and_preview_is_not_saved(self):
        self.registry.set_schedule_publication_policy(1001, "sound", "update", "new")
        plan = self.draft()
        approved = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertIsNotNone(approved["approved"])
        # «Запустить заново»: прежний опрос откладывается, новый — в чат.
        self.registry.move_readiness_run(self.run["id"], f"2026-11#{self.run['id']}")
        self.bot.send_poll.return_value = SimpleNamespace(
            message_id=13, poll=SimpleNamespace(id="poll-2"),
        )
        run = asyncio.run(readiness.launch_run(
            self.bot, self.registry, self.service(), 2026, 11,
            datetime(2026, 10, 30, 20, 0, tzinfo=TZ), TZ, LOG, 4096,
        ))
        kept = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(kept["approved"], approved["approved"])
        self.assertEqual(kept["baseline"], approved["baseline"])
        self.assertEqual(kept["message_ids"], [11])
        self.bot.unpin_chat_message.assert_not_awaited()
        self.assertEqual(schedule_plan.plan_events(kept, self.people()), schedule_plan.plan_events(approved, self.people()))
        # Предварительный: по текущим ответам (их нет — все не ответили),
        # в базе ничего не меняется.
        before = self.registry.get_schedule_plan("sound", "2026-11")
        preview = asyncio.run(schedule_plan.build_draft(
            self.registry, run, None, LOG, save=False,
        ))
        self.assertEqual(preview["run_id"], run["id"])
        self.assertIsNone(preview["approved"])
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11"), before
        )
        summary = schedule_plan.plan_summary(self.registry, preview, run)
        self.assertIn(
            "📝 Черновик", schedule_plan.plan_text("ЗВУК", preview, summary, TZ)
        )
        # Опрос завершён — новый черновик, утверждение — новая публикация
        # и удаление прежней.
        self.registry.close_readiness_run(run["id"])
        run = self.registry.get_readiness_run_by_id(run["id"])
        fresh = asyncio.run(
            schedule_plan.ensure_plan(self.registry, run, None, LOG)
        )
        self.assertEqual(fresh["run_id"], run["id"])
        self.bot.send_message.reset_mock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=31)
        published = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), fresh, 1001, LOG, 4096,
        ))
        self.assertEqual(published["message_ids"], [31])
        self.assertIn("обновлён", self.bot.send_message.await_args.args[1])
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.delete_message.assert_awaited_with(-1005555, 11)

    def test_new_poll_keeps_excel_plan(self):
        events = [event(date(2026, 11, 8), ("звук", "Алексей"))]
        loaded = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, events)
        self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=loaded["dates"],
            tasks=loaded["tasks"], slots=loaded["slots"], days=loaded["days"],
        )
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11")["source"], "excel"
        )
        self.registry.move_readiness_run(self.run["id"], f"2026-11#{self.run['id']}")
        self.bot.send_poll.return_value = SimpleNamespace(
            message_id=13, poll=SimpleNamespace(id="poll-3"),
        )
        asyncio.run(readiness.launch_run(
            self.bot, self.registry, self.service(), 2026, 11,
            datetime(2026, 10, 30, 20, 0, tzinfo=TZ), TZ, LOG, 4096,
        ))
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(plan["approved"], loaded["slots"])
        self.assertEqual(plan["source"], "excel")
        self.assertIsNone(plan["run_id"])

    def test_next_month_poll_keeps_current_month_approved(self):
        """Опрос следующего месяца не отменяет утверждённый график текущего:
        по нему идут напоминания, пока его месяц не закончился."""
        plan = self.draft()
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.bot.send_poll.return_value = SimpleNamespace(
            message_id=14, poll=SimpleNamespace(id="poll-dec"),
        )
        asyncio.run(readiness.launch_run(
            self.bot, self.registry, self.service(), 2026, 12,
            datetime(2026, 11, 26, 20, 0, tzinfo=TZ), TZ, LOG, 4096,
        ))
        november = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertIsNotNone(november["approved"])
        self.assertNotEqual(schedule_plan.plan_events(november, self.people()), [])
        self.bot.unpin_chat_message.assert_not_awaited()

    def test_common_template_once_in_both_channels_after_multiline_heading(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            code = self.registry.issue_max_link_code(1001, "sound")
            self.registry.redeem_max_link_code(code, -9001, "Команда")
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.registry.set_readiness_settings(
                1001, "sound", plan_title_template="График {service_name}\nВажное",
                plan_common_template="Сверьте даты за {month}",
            )
            plan = self.max_schedule_draft()
            approved = self.registry.approve_schedule_without_publication(
                1001, "sound", plan["month"], expected_version=self.registry.schedule_plan_version(plan),
            )
            session.request.assert_not_called()
            self.bot.send_message.reset_mock()
            await schedule_plan.publish(
                self.bot, self.registry, self.service(), approved, 1001, LOG, 4096, approved_only=True,
            )
            for text in (session.request.call_args.kwargs["json"]["text"],
                         self.bot.send_message.await_args.args[1]):
                self.assertEqual(text.count("Сверьте даты за ноябрь 2026"), 1)
                self.assertIn("Важное", text)
                self.assertIn("Алексей", text)

        asyncio.run(run())

    def test_preview_and_manual_send_keep_common_then_one_off_note_without_editing_approval(self):
        from tests.test_max_api import mock_max

        async def run():
            client, session, _ = mock_max()
            self.registry.max_client = client
            self.registry.redeem_max_link_code(self.registry.issue_max_link_code(1001, "sound"), -9001, "Команда")
            await client.deliver(self.registry, LOG)
            session.request.reset_mock()
            self.registry.set_readiness_settings(
                1001, "sound", plan_title_template="График {service_name}\nПервая строка",
                plan_common_template="Сверьте {month}\nОбщий абзац",
            )
            plan = self.max_schedule_draft()
            self.bot.send_message.reset_mock()
            approved = self.registry.approve_schedule_without_publication(
                1001, "sound", plan["month"], expected_version=self.registry.schedule_plan_version(plan),
            )
            self.bot.send_message.assert_not_awaited()
            session.request.assert_not_called()
            service = self.service()
            note = "Зал 2\nРазово {month}"
            preview = schedule_plan.approved_publication_preview(self.registry, service, approved, extra_text=note)
            sent = await schedule_plan.publish(
                self.bot, self.registry, service, approved, 1001, LOG, 4096,
                approved_only=True, expected_text=preview, extra_text=note,
            )
            self.assertEqual(sent["approved_at"], approved["approved_at"])
            for body in (preview, self.bot.send_message.await_args.args[1],
                         session.request.call_args.kwargs["json"]["text"]):
                self.assertIn("Первая строка\n\nСверьте ноябрь 2026\nОбщий абзац\n\n" + note + "\n\n", body)
                for fragment in ("График Звук", "Первая строка", "Общий абзац", note):
                    self.assertEqual(body.count(fragment), 1)
            clean = schedule_plan.approved_publication_preview(self.registry, service, sent)
            self.assertNotIn(note, clean)
            self.assertEqual(clean.count("Общий абзац"), 1)

        asyncio.run(run())

    def test_approval_is_silent_and_changes_compare_to_last_post(self):
        def approve(plan):
            return self.registry.approve_schedule_without_publication(
                1001, "sound", plan["month"], expected_version=self.registry.schedule_plan_version(plan),
            )

        def publish(plan, notice=None):
            return asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                approved_only=True, expected_notice=notice,
            ))

        self.registry.set_readiness_settings(1001, "sound", plan_common_template="Наш месяц {month}")
        self.bot.send_message.reset_mock()
        first = approve(self.max_schedule_draft())
        self.bot.send_message.assert_not_awaited()
        sent = publish(first)
        self.assertIn("Наш месяц ноябрь 2026", self.bot.send_message.await_args.args[1])
        self.bot.send_message.reset_mock()
        slots = sent["slots"]
        for day in ("2026-11-01", "2026-11-08"):
            slots[day]["звук"] = ["Борис"]
            current = approve(self.registry.set_schedule_slots(1001, "sound", "2026-11", slots))
        self.bot.send_message.assert_not_awaited()
        self.bot.edit_message_text.assert_not_awaited()
        notice = schedule_plan.approved_update_notice(self.registry, self.service(), current)
        for day in ("01.11", "08.11"):
            self.assertIn(day, notice)
        with self.assertRaisesRegex(ValueError, "Уведомление изменилось"):
            publish(current, "старый текст")
        self.bot.edit_message_text.assert_not_awaited()
        published = publish(current, notice)
        self.bot.send_message.assert_awaited_once()
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), published))

    @unittest.mock.patch("bot.service_registry._current_month", return_value="2026-11")
    def test_approved_notice_uses_resolved_dates_from_the_last_telegram_post(self, _month):
        def approve(plan):
            return self.registry.approve_schedule_without_publication(
                1001, "sound", plan["month"], expected_version=self.registry.schedule_plan_version(plan),
            )

        def publish(plan, notice=None):
            return asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                approved_only=True, expected_notice=notice,
            ))

        sent = publish(approve(self.max_schedule_draft()))
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        changed = self.registry.get_schedule_plan("sound", sent["month"])
        self.assertTrue(changed["republish"])
        approved = approve(changed)
        self.assertFalse(approved["republish"])
        self.assertEqual(approved["approved_days"], sent["approved_days"])
        self.assertEqual(approved["approved"], sent["approved"])
        notice = schedule_plan.approved_update_notice(self.registry, self.service(), approved)
        self.assertIn("пт 30.10", notice)
        self.assertIn("LINK:501:", notice)
        self.assertNotIn("Дмитрий", notice)
        posted = publish(approved, notice)
        self.assertIn("пт 30.10", self.bot.send_message.await_args.args[1])
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), posted))
        # Making the personal Friday explicit keeps the same effective date.
        same = approve(self.registry.set_schedule_day(
            1001, "sound", sent["month"], "2026-11-01", "Алексей", -2, task="звук",
        ))
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), same))

    @unittest.mock.patch("bot.service_registry._current_month", return_value="2026-11")
    def test_approved_notice_compares_flexible_window_but_preserves_fixed_days(self, _month):
        day, task = "2026-11-08", "звук"
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=1)
        draft = self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=self.run["id"], dates=[day],
            tasks=[{"name": task, "needed": 2, "max": 2, "window": [-1, 1], "default_day": -1}],
            slots={day: {task: ["Алексей", "Борис"]}}, last_served={}, days={day: {"Борис": -1}},
        )

        def approve(plan):
            return self.registry.approve_schedule_without_publication(
                1001, "sound", "2026-11", expected_version=self.registry.schedule_plan_version(plan),
            )

        def publish(plan, notice=None):
            return asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                approved_only=True, expected_notice=notice,
            ))

        first = publish(approve(draft))
        self.assertEqual(first["baseline"]["last_telegram"]["window"], [-1, 1])
        self.bot.send_message.reset_mock()
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=2)
        draft = self.registry.get_schedule_plan("sound", "2026-11")
        changes = schedule_plan.approval_window_changes(first, draft, self.people())
        self.assertIn("пн 09.11", changes[0])
        self.assertIn("вт 10.11", changes[0])
        current = approve(draft)
        self.bot.send_message.assert_not_awaited()
        self.bot.edit_message_text.assert_not_awaited()
        notice = schedule_plan.approved_update_notice(self.registry, self.service(), current)
        self.assertIn("сб 07.11 – вт 10.11", notice)
        self.assertIn("LINK:501:", notice)
        self.assertNotIn("LINK:502:", notice)
        posted = publish(current, notice)
        self.bot.send_message.assert_awaited_once()
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), posted))

        # A fixed assignment on the first day of a period is still a change.
        fixed = approve(self.registry.set_schedule_day(1001, "sound", "2026-11", day, "Алексей", -1))
        fixed_notice = schedule_plan.approved_update_notice(self.registry, self.service(), fixed)
        self.assertIn("сб 07.11", fixed_notice)
        self.assertNotIn("вт 10.11", fixed_notice)
        publish(fixed, fixed_notice)
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=3)
        draft = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(schedule_plan.approval_window_changes(draft, draft, self.people()), [])
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), approve(draft)))

    def test_excel_reapproval_remembers_resolved_dates_of_legacy_post(self):
        plan = self.max_schedule_draft()
        day = "2026-11-01"
        previous = {"slots": plan["slots"], "days": {}}
        self.registry.approve_schedule_plan(
            1001, "sound", plan["month"], plan["slots"], chat_id=-1005555, message_id=11,
            approved_slot_days={day: {"звук": {"Алексей": -2}}},
            baseline={**previous, "last_telegram": previous},
        )
        current = self.registry.import_excel_plan(
            1001, "sound", plan["month"], dates=plan["dates"], tasks=plan["tasks"],
            slots=plan["slots"], days={}, approved_slot_days={day: {"звук": {"Алексей": 0}}},
        )
        notice = schedule_plan.approved_update_notice(self.registry, self.service(), current)
        self.assertIn("вс 01.11", notice)
        self.assertEqual(notice.count("LINK:501:"), 1)

    def _legacy_friday_post(self):
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        plan = self.max_schedule_draft()
        posted = self.registry.approve_schedule_plan(
            1001, "sound", plan["month"], plan["slots"], chat_id=-1005555, message_id=11,
        )
        self.assertFalse(posted["approved_slot_days"])
        self.assertIn("пт 30.10", schedule_plan.approved_publication_preview(self.registry, self.service(), posted))
        return posted

    def test_legacy_post_personal_day_on_reapproval(self):
        posted = self._legacy_friday_post()
        current = self.registry.approve_schedule_without_publication(
            1001, "sound", posted["month"], expected_version=self.registry.schedule_plan_version(posted),
        )
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), current))

    def test_personal_day_change_preserves_legacy_post_before_first_edit(self):
        posted = self._legacy_friday_post()
        with unittest.mock.patch("bot.service_registry._current_month", return_value=posted["month"]):
            self.registry.set_service_member_day(1001, "sound", "Алексей", -1)
            self.registry.set_service_member_day(1001, "sound", "Алексей", 0)
        draft = self.registry.get_schedule_plan("sound", posted["month"])
        self.assertIn("пт 30.10", schedule_plan.approved_publication_preview(self.registry, self.service(), draft))
        self.assertEqual(draft["approved_slot_days"]["2026-11-01"]["звук"]["Алексей"], -2)
        current = self.registry.approve_schedule_without_publication(
            1001, "sound", posted["month"], expected_version=self.registry.schedule_plan_version(draft),
        )
        self.assertEqual(current["baseline"]["last_telegram"]["slot_days"]["2026-11-01"]["звук"]["Алексей"], -2)
        self.assertIn("вс 01.11", schedule_plan.approved_update_notice(self.registry, self.service(), current))

    def test_legacy_post_last_sunday_keeps_next_month_assignment(self):
        self.registry.set_service_member_day(1001, "sound", "Алексей", 2)
        plan = self.max_schedule_draft()
        self.registry.approve_schedule_plan(
            1001, "sound", plan["month"], plan["slots"], chat_id=-1005555, message_id=11,
        )
        with unittest.mock.patch("bot.service_registry._current_month", return_value="2026-12"):
            self.registry.set_service_member_day(1001, "sound", "Алексей", 3)
        draft = self.registry.get_schedule_plan("sound", plan["month"])
        by_key = {person["key"]: person for person in self.people()}
        self.assertEqual(schedule_plan.task_moments(draft, by_key, "2026-11-29", "звук", approved=True),
                         [(date(2026, 12, 1), "Алексей")])
        self.assertEqual(schedule_plan.task_moments(draft, by_key, "2026-11-29", "звук"),
                         [(date(2026, 12, 2), "Алексей")])
        self.assertIn("вт 01.12", schedule_plan.approved_publication_preview(self.registry, self.service(), draft))

    def test_same_sunday_assignment_lines_in_all_schedule_views(self):
        day = "2026-11-01"
        self.registry.set_service_member_short_name(1001, "sound", "Алексей", "Лёша")
        self.registry.set_service_task_schedule_label(1001, "sound", "звук", False)
        self.registry.set_service_task_schedule_label(1001, "sound", "сборка", True)
        self.registry.set_readiness_phrase(1001, "sound", "empty", "нужна помощь")
        plan = self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=[day],
            tasks=schedule_plan.plan_tasks(self.registry, "sound"),
            slots={day: {"звук": ["Алексей"], "сборка": []}}, last_served={},
        )
        plan = schedule_plan.visible_schedule(self.registry, plan)
        people = self.people()
        summary = schedule_plan.plan_summary(self.registry, plan, None)
        settings = self.registry.get_readiness_settings("sound")
        empty = readiness.phrase(settings, "empty")
        expected = "🗓 01.11\n  • Лёша\n  🧰 сборка: нужна помощь"
        draft = schedule_plan.plan_text("ЗВУК", plan, summary, TZ, empty=empty)
        telegram = schedule_plan.publication_text(self.service(), plan, people, settings=settings)
        overview = schedule_plan.month_overview(self.registry, 1001, "sound", date(2026, 11, 1))
        excel = "\n".join(schedule_plan.excel_preview_lines(plan, people, (0, 0), empty=empty))
        max_body = schedule_plan.max_assignment_body(
            "sound", plan["slots"], self.registry.service_display_names("sound"),
            schedule_labels=plan["schedule_labels"], empty=empty,
        )
        for text in (draft, telegram, overview, excel, max_body):
            with self.subTest(text=text):
                self.assertIn(expected, plain_text(text))
        self.assertIn("LINK:501:", telegram)
        self.assertIn("LINK:501:", overview)
        self.assertIn("⚠️ 01.11 «сборка»: никого", draft)
        self.assertNotIn("⚠️", telegram)

    def test_weekly_renderer_preserves_removal_order_marks_and_shortages(self):
        day = "2027-01-03"
        plan = {
            "service_id": "sound", "month": "2027-01", "dates": [day], "days": {},
            "tasks": [{"name": "звук", "needed": 2}, {"name": "сборка", "needed": 2, "day": -4}],
            "slots": {day: {"звук": ["Борис"], "сборка": ["Алексей"]}},
            "schedule_labels": {"звук"}, "approved": None,
        }
        numbered = []
        lines = schedule_plan.plan_day_lines(
            plan, day, {}, {"Алексей": "Лёша"}, (0, 0),
            lambda key, *_: "°" if key == "Алексей" else "*", numbered_assignments=numbered,
        )
        self.assertEqual(lines, [
            "🗓 Неделя 28.12–03.01", "  ср 30.12", "    • 1. Лёша°", "    ⚠️ 1 из 2",
            "  вс 03.01", "    🎚️ звук · ⚠️ 1 из 2", "      • 2. Борис*",
        ])
        self.assertEqual(numbered, [("сборка", "Алексей"), ("звук", "Борис")])
        published = schedule_plan.publication_text(self.service(), plan, self.people())
        self.assertIn("  ср 30.12\n    • Алексей\n  вс 03.01\n    🎚️ звук\n      • Борис", plain_text(published))
        self.assertNotIn("⚠️", published)

    def test_hidden_task_labels_keep_personal_dates_and_distinct_assignments(self):
        day = "2027-01-03"
        plan = {
            "service_id": "sound", "month": "2027-01", "dates": [day], "approved": None,
            "days": {day: {schedule_plan.task_day_key("Алексей", "сборка"): 1}},
            "tasks": [{"name": "звук", "needed": 1}, {"name": "сборка", "needed": 1, "day": -4}],
            "slots": {day: {"звук": ["Борис"], "сборка": ["Алексей"]}},
            "schedule_labels": set(),
        }
        published = schedule_plan.publication_text(self.service(), plan, self.people())
        self.assertIn("🗓 Неделя 28.12–04.01", published)
        self.assertIn("  ср 30.12\n    • Алексей (пн 04.01)\n  вс 03.01\n    • Борис", plain_text(published))
        actual = schedule_plan.excel_preview_lines(plan, self.people(), (0, 0))
        self.assertEqual(actual, ["", "🗓 вс 03.01", "  • Борис", "", "🗓 пн 04.01", "  • Алексей"])
        self.assertEqual(
            schedule_plan.schedule_week_label(date(2027, 1, 3), date(2027, 1, 4)),
            "Неделя 28.12–04.01",
        )

    def test_excel_candidate_shows_one_sunday_and_one_person_per_line(self):
        day = "2027-01-03"
        roles = {"старший": ["Анна"], "в смене": ["Борис", "Вера"], "скатерти": [], "пироги": ["Галина"]}
        plan = {"service_id": "kitchen", "month": "2027-01", "dates": [day], "days": {},
                "tasks": [{"name": task, "day": 0} for task in roles], "slots": {day: roles}}
        lines = schedule_plan.excel_preview_lines(plan, [], (0, 0))
        text = "\n".join(lines)
        self.assertEqual(text.count("03.01"), 1)
        self.assertIn("🗓 03.01", lines)
        self.assertIn("в смене\n    • Борис\n    • Вера", text)
        self.assertIn("скатерти: —", text)
        self.assertNotIn(";", text)
        self.assertNotIn("утверждён", text)

    def test_excel_candidate_groups_by_actual_day_even_when_task_normally_earlier(self):
        day = "2027-01-03"
        key = schedule_plan.task_day_key("Борис", "спевка")
        plan = {"service_id": "sound", "month": "2027-01", "dates": [day],
                "days": {day: {key: 0}},
                "tasks": [{"name": "звук", "day": 0}, {"name": "спевка", "day": -4}],
                "slots": {day: {"звук": ["Анна"], "спевка": ["Борис"]}}}
        text = "\n".join(schedule_plan.excel_preview_lines(plan, [], (0, 0)))
        self.assertEqual(text.count("03.01"), 1)
        self.assertNotIn("30.12", text)
        self.assertIn("спевка\n    • Борис", text)
        self.assertEqual(plan["tasks"][1]["day"], -4)
        plan["slots"][day]["спевка"].append("Вера")
        text = "\n".join(schedule_plan.excel_preview_lines(plan, [], (0, 0)))
        self.assertIn("ср 30.12", text)
        self.assertLess(text.index("• Вера"), text.index("🗓 вс 03.01"))
        self.assertGreater(text.index("• Борис"), text.index("🗓 вс 03.01"))

    def test_excel_candidate_groups_adjacent_weeks_and_preserves_empty_windows(self):
        first, second = "2027-01-03", "2027-01-10"
        plan = {"service_id": "sound", "month": "2027-01", "dates": [first, second],
                "days": {first: {schedule_plan.task_day_key("Анна", "звук"): 5}},
                "tasks": [{"name": "звук"}, {"name": "спевка", "day": -2}],
                "slots": {first: {"звук": ["Анна"]}, second: {"спевка": ["Борис"]}}}
        text = "\n".join(schedule_plan.excel_preview_lines(plan, [], (-2, 1)))
        self.assertEqual(text.count("🗓 пт 08.01\n"), 1)
        self.assertIn("звук\n    • Анна", text)
        self.assertIn("спевка\n    • Борис", text)
        self.assertIn("пт 08.01 – пн 11.01", text)
        self.assertNotIn("пт 01.01 – пн 04.01", text)

    def test_excel_candidate_empty_cleaning_day_keeps_service_window(self):
        day = "2027-01-10"
        plan = {"service_id": "office_cleaning", "month": "2027-01", "dates": [day],
                "days": {}, "tasks": [{"name": "Уборка"}], "slots": {day: {"Уборка": []}}}
        lines = schedule_plan.excel_preview_lines(plan, [], (-4, 1))
        self.assertIn("🗓 6–11 янв.", lines)
        self.assertIn("  —", lines)

    def test_excel_candidate_preserves_distinct_dates_and_sheet_boundary(self):
        day = "2027-01-03"
        plan = {"service_id": "sound", "month": "2027-01", "dates": [day], "days": {},
                "tasks": [{"name": "звук", "day": 0}, {"name": "спевка", "day": -4}],
                "slots": {day: {"звук": ["Анна"], "спевка": ["Борис"]}}}
        text = "\n".join(schedule_plan.excel_preview_lines(plan, [], (0, 0)))
        self.assertIn("ср 30.12", text)
        self.assertIn("вс 03.01", text)
        self.assertIn("• Борис", text)
        self.assertIn("это лист", text)

    def test_legacy_post_personal_day_on_excel_import(self):
        posted = self._legacy_friday_post()
        current = self.registry.import_excel_plan(
            1001, "sound", posted["month"], dates=posted["dates"], tasks=posted["tasks"],
            slots=posted["slots"], days={}, approved_slot_days=schedule_plan.approved_slot_days(posted, self.people()),
        )
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), current))

    def test_publishing_legacy_approval_freezes_personal_day_used_in_preview(self):
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        plan = self.max_schedule_draft()
        legacy = self.registry.approve_schedule_plan(
            1001, "sound", plan["month"], plan["slots"], chat_id=None, message_id=None,
        )
        self.assertFalse(legacy["approved_slot_days"])
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), legacy, 1001, LOG, 4096, approved_only=True,
        ))
        self.assertIn("пт 30.10", self.bot.send_message.await_args.args[1])
        posted = self.registry.get_schedule_plan("sound", plan["month"])
        current = self.registry.approve_schedule_without_publication(
            1001, "sound", plan["month"], expected_version=self.registry.schedule_plan_version(posted),
        )
        self.assertIsNone(schedule_plan.approved_update_notice(self.registry, self.service(), current))

    def test_notice_keeps_one_off_date_of_newly_assigned_person(self):
        plan = self.max_schedule_draft()
        self.registry.approve_schedule_plan(
            1001, "sound", plan["month"], plan["slots"], chat_id=-1005555, message_id=11,
        )
        day = "2026-11-01"
        plan["slots"][day]["звук"] = ["Борис"]
        current = self.registry.import_excel_plan(
            1001, "sound", plan["month"], dates=plan["dates"], tasks=plan["tasks"],
            slots=plan["slots"], days={day: {"Борис": -2}},
        )
        notice = plain_text(schedule_plan.approved_update_notice(self.registry, self.service(), current))
        self.assertIn("Алексей → Борис", notice)
        self.assertIn("Борис: пт 30.10", notice)

    def _replace_approved_post(self, *, keep_old_mention=False, fail_reply=False):
        def approve(plan):
            return self.registry.approve_schedule_without_publication(
                1001, "sound", plan["month"], expected_version=self.registry.schedule_plan_version(plan),
            )

        first = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), approve(self.max_schedule_draft()),
            1001, LOG, 4096, approved_only=True,
        ))
        slots = first["slots"]
        for day in first["dates"][:1] if keep_old_mention else first["dates"]:
            slots[day]["звук"] = ["Борис"]
        current = approve(self.registry.set_schedule_slots(1001, "sound", first["month"], slots))
        notice = schedule_plan.approved_update_notice(self.registry, self.service(), current)
        self.assertIn("LINK:501:", notice)
        self.assertIn("LINK:502:", notice)
        self.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=unittest.mock.MagicMock(), message="Bad Request: message to edit not found",
        )
        self.bot.send_message.reset_mock()
        self.bot.send_message.side_effect = [
            SimpleNamespace(message_id=21), RuntimeError("network") if fail_reply else SimpleNamespace(message_id=22),
        ]
        result = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), current, 1001, LOG, 4096,
            approved_only=True, expected_notice=notice,
        ))
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(result["message_ids"], [21])
        self.assertIn("Алексей → Борис", self.bot.send_message.await_args_list[0].args[1])
        return result, notice

    def test_approved_replacement_replies_to_new_post_if_original_mention_missing(self):
        result, _ = self._replace_approved_post()
        self.assertIsNone(result["unsent_notice"])
        post, reply = self.bot.send_message.await_args_list
        self.assertNotIn("tg://user?id=501", post.args[1])
        self.assertEqual(reply.kwargs["reply_parameters"].message_id, 21)
        self.assertIn("tg://user?id=501", reply.args[1])
        self.assertIn("tg://user?id=502", reply.args[1])

    def test_approved_replacement_keeps_unsent_notice_for_private_fallback(self):
        result, notice = self._replace_approved_post(fail_reply=True)
        self.assertEqual(result["unsent_notice"], plain_text(notice))

    def test_approved_replacement_skips_duplicate_if_lines_and_mentions_already_in_post(self):
        result, _ = self._replace_approved_post(keep_old_mention=True)
        self.assertIsNone(result["unsent_notice"])
        self.bot.send_message.assert_awaited_once()
        for user in (501, 502):
            self.assertIn(f"tg://user?id={user}", self.bot.send_message.await_args.args[1])

    def test_manual_publication_keeps_approval_and_updates_reimported_excel(self):
        from bot.ui import plain_text, render_screen_chunks

        def import_month(name):
            loaded = schedule_plan.excel_plan(
                self.registry, "sound", 2026, 11,
                [event(date(2026, 11, 1), ("звук", name)),
                 event(date(2026, 11, 29), ("звук", "Борис"))],
            )
            return self.registry.import_excel_plan(
                1001, "sound", "2026-11", dates=loaded["dates"], tasks=loaded["tasks"],
                slots=loaded["slots"], days=loaded["days"],
                approved_slot_days=schedule_plan.approved_slot_days(loaded, self.people()),
            )

        approved = import_month("Алексей")
        changed = {
            day: {task: list(names) for task, names in tasks.items()}
            for day, tasks in approved["slots"].items()
        }
        changed["2026-11-01"]["звук"] = ["Борис"]
        approved = self.registry.set_schedule_slots(1001, "sound", "2026-11", changed)
        preview = schedule_plan.approved_publication_preview(self.registry, self.service(), approved)
        self.assertIn("Алексей", plain_text(preview))
        self.assertIn("29.11", preview)
        self.bot.send_message.reset_mock()
        sent = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), approved, 1001, LOG, 4096,
            approved_only=True, expected_text=preview,
        ))
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[1], render_screen_chunks(preview)[0])
        self.assertEqual(sent["approved"], approved["approved"])
        self.assertEqual(sent["approved_at"], approved["approved_at"])
        self.assertTrue(sent["dirty"])
        self.assertEqual(sent["message_ids"], [11])

        reimported = import_month("Борис")
        self.assertEqual(reimported["message_ids"], [11])
        self.assertTrue(reimported["dirty"])
        self.assertTrue(import_month("Борис")["dirty"])
        reimported = self.registry.get_schedule_plan("sound", "2026-11")
        self.bot.send_message.reset_mock()
        updated = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), reimported, 1001, LOG, 4096,
            approved_only=True,
        ))
        self.assertTrue(updated["publication_edited"])
        self.assertFalse(updated["dirty"])
        self.assertFalse(import_month("Борис")["dirty"])
        updated = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(updated["message_ids"], [11])
        self.bot.send_message.assert_not_awaited()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 11)

        from aiogram.exceptions import TelegramBadRequest

        self.bot.edit_message_text.side_effect = TelegramBadRequest(
            method=None, message="message to edit not found",
        )
        self.registry.set_schedule_publication_show_changes(1001, "sound", False)
        self.registry.set_readiness_settings(
            1001, "sound",
            plan_title_template="График\nУведомления настроены.",
            plan_update_template="График обновлён",
        )
        preview = schedule_plan.approved_publication_preview(self.registry, self.service(), updated)
        self.assertIn("Уведомления настроены.", preview)
        self.assertIn("Борис", plain_text(preview))
        self.assertNotIn("обновлён", preview)
        self.assertNotIn("Изменения:", preview)
        self.bot.send_message.return_value = SimpleNamespace(message_id=51)
        callback = unittest.mock.Mock(side_effect=RuntimeError("notification failed"))
        with (
            unittest.mock.patch.object(self.registry, "on_change", callback),
            self.assertLogs("bot.service_registry", level="ERROR"),
        ):
            recreated = asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), updated, 1001, LOG, 4096,
                approved_only=True, expected_text=preview,
            ))
        callback.assert_called_once_with()
        self.assertFalse(recreated["publication_edited"])
        self.assertEqual(recreated["message_ids"], [51])
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["message_ids"], [51])
        self.assertEqual(self.bot.send_message.await_args.args[1], render_screen_chunks(preview)[0])
        self.bot.delete_message.assert_any_await(self.service()["group_chat_id"], 11)

    def test_add_format_keeps_legacy_message_and_updates_both_after_new_approval(self):
        day = "2026-11-01"
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        self.registry.set_schedule_publication_policy(1001, "sound", "switch", "add")
        picture = BytesIO()
        Image.new("RGB", (200, 300)).save(picture, format="PNG")
        png = picture.getvalue()
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=16))
        self.bot.edit_message_media = AsyncMock()

        def publish(current, *, mode="text", image=None, approved_only=True):
            return asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), current, 1001, LOG, 4096,
                approved_only=approved_only, mode=mode, png_data=image,
            ))

        posted = publish(plan)
        self.assertNotIn("additional_publication", posted)
        both = publish(posted, mode="png", image=png)
        self.assertEqual(both["message_ids"], [16])
        self.assertEqual(both["additional_publication"]["message_ids"], [11])
        self.bot.delete_message.assert_not_awaited()

        repeated = publish(both)
        self.assertTrue(repeated["publication_edited"])
        self.assertEqual(repeated["message_ids"], [11])
        self.assertEqual(repeated["additional_publication"]["message_ids"], [16])
        self.bot.edit_message_media.assert_not_awaited()
        self.bot.send_photo.assert_awaited_once()

        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", {day: {"звук": ["Борис"]}},
        )
        self.bot.send_message.reset_mock()
        both_updated = publish(changed, image=png, approved_only=False)
        self.assertEqual(both_updated["message_ids"], [11])
        self.assertEqual(both_updated["additional_publication"]["message_ids"], [16])
        self.assertEqual(self.bot.edit_message_media.await_args.kwargs["message_id"], 16)
        self.assertIn("Борис", self.bot.edit_message_text.await_args.args[0])
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs["reply_parameters"].message_id, 11)

        reimported = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        self.assertTrue(reimported["publication_stale"])
        self.bot.edit_message_media.reset_mock()
        self.bot.send_message.reset_mock()
        reimported = publish(reimported, image=png)
        self.assertFalse(reimported["publication_stale"])
        self.bot.edit_message_media.assert_awaited_once()
        self.assertIn("Алексей", self.bot.edit_message_text.await_args.args[0])
        self.bot.send_message.assert_not_awaited()

        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", {day: {"звук": ["Борис"]}},
        )
        self.bot.edit_message_media.side_effect = TelegramBadRequest(
            method=None, message="message to edit not found",
        )
        new_picture = BytesIO()
        Image.new("RGB", (200, 300), color="blue").save(new_picture, format="PNG")
        new_png = new_picture.getvalue()
        self.bot.send_photo.side_effect = RuntimeError("photo unavailable")
        with self.assertRaisesRegex(ValueError, "мог обновиться частично"):
            publish(changed, image=new_png, approved_only=False)
        partial = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertTrue(partial["publication_stale"])
        self.assertEqual(partial["approved"], reimported["approved"])
        self.assertEqual(partial["additional_publication"], reimported["additional_publication"])
        self.assertIn("Борис", self.bot.edit_message_text.await_args.args[0])
        self.bot.edit_message_media.side_effect = None
        self.bot.edit_message_media.reset_mock()
        self.bot.send_photo.side_effect = None
        reconciled = publish(partial, image=png)
        self.assertFalse(reconciled["publication_stale"])
        self.assertEqual(reconciled["slots"][day]["звук"], ["Борис"])
        self.assertIn("Алексей", self.bot.edit_message_text.await_args.args[0])
        self.bot.edit_message_media.assert_awaited_once()
        recovered_png = self.bot.edit_message_media.await_args.kwargs
        self.assertEqual(recovered_png["message_id"], 16)
        self.assertEqual(recovered_png["media"].media.data, png)

        self.registry.set_schedule_publication_policy(1001, "sound", "update", "new")
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", {day: {"звук": ["Борис"]}},
        )
        self.bot.send_message.return_value = SimpleNamespace(message_id=31)
        self.bot.send_photo.side_effect = RuntimeError("photo unavailable")
        with self.assertRaisesRegex(RuntimeError, "photo unavailable"):
            publish(changed, image=png, approved_only=False)
        self.bot.delete_message.assert_awaited_once_with(-1005555, 31)
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11"), changed)

        self.bot.send_photo.side_effect = None
        self.bot.send_photo.return_value = SimpleNamespace(message_id=32)
        self.bot.delete_message.side_effect = TelegramBadRequest(method=None, message="cannot delete")
        refreshed = publish(changed, image=png, approved_only=False)
        self.assertEqual(refreshed["message_ids"], [31])
        self.assertEqual(refreshed["additional_publication"]["message_ids"], [32])
        self.assertTrue(refreshed["publication_cleanup_failed"])
        self.bot.unpin_chat_message.assert_any_await(-1005555, message_id=11)
        self.bot.unpin_chat_message.assert_any_await(-1005555, message_id=16)

        self.registry.set_schedule_publication_policy(1001, "sound", "update", "edit")
        self.registry.set_schedule_publication_policy(1001, "sound", "switch", "replace")
        self.bot.delete_message.side_effect = None
        self.bot.send_message.reset_mock()
        self.assertIn("удалит", schedule_plan.publication_preview_action(self.service(), refreshed, ("text",)))
        single = publish(refreshed)
        self.assertEqual(single["message_ids"], [31])
        self.assertNotIn("additional_publication", single)
        self.bot.send_message.assert_not_awaited()
        self.bot.delete_message.assert_awaited_with(-1005555, 32)
        self.assertEqual(schedule_plan.publication_preview_action(self.service(), single, ("text",)),
                         "Обновится сообщение в чате.")

    def test_text_to_png_checks_all_continuations_before_editing(self):
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=["2026-11-01"],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={"2026-11-01": {"звук": ["Алексей"]}}, days={},
        )
        posted = self.registry.save_schedule_publication(
            1001, "sound", plan, chat_id=self.service()["group_chat_id"],
            message_ids=[11, 12, 13], thread_id=None, target_thread_id=None,
            baseline=schedule_plan.published_baseline(plan),
        )
        self.registry.set_readiness_settings(
            1001, "sound", plan_title_template="📅" * 512 + "\nУведомления настроены.",
            plan_update_template="🔄" * 512 + "\nУведомления обновлены.",
        )
        self.bot.edit_message_media = AsyncMock()
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=16))
        self.bot.send_message.side_effect = RuntimeError("continuation unavailable")
        with (
            unittest.mock.patch("bot.schedule_png.fits_telegram_photo", return_value=True),
            self.assertRaisesRegex(RuntimeError, "continuation unavailable"),
        ):
            asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), posted, 1001, LOG, 4096,
                approved_only=True, png_data=b"png",
            ))
        self.bot.edit_message_media.assert_not_awaited()
        self.bot.send_photo.assert_awaited_once()
        self.bot.delete_message.assert_awaited_once_with(self.service()["group_chat_id"], 16)
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["message_ids"], [11, 12, 13])

    def test_publication_notifies_about_added_person_in_occupied_shift(self):
        day = "2026-11-01"
        self.registry.set_service_task_people_needed(1001, "sound", "звук", 1, 2)
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 2}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            approved_only=True, mode="text",
        ))
        self.bot.send_message.reset_mock()
        updated = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", {day: {"звук": ["Алексей", "Борис"]}},
        )
        saved = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), updated, 1001, LOG, 4096,
            mode="text",
        ))
        self.assertEqual(saved["approved"][day]["звук"], ["Алексей", "Борис"])
        self.bot.send_message.assert_awaited_once()
        body = self.bot.send_message.await_args.args[1]
        self.assertIn('добавлен — <a href="tg://user?id=502">Борис</a>', body)
        self.assertNotIn("никого →", body)

    def test_move_republishes_both_formats_in_new_topic(self):
        plan = self.draft()
        self.registry.set_schedule_publication_policy(1001, "sound", "switch", "add")
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=16))
        with unittest.mock.patch("bot.schedule_png.fits_telegram_photo", return_value=True):
            posted = asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            ))
            asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), posted, 1001, LOG, 4096,
                approved_only=True, png_data=b"png",
            ))
            self.registry.set_group_thread(1001, "sound", -1005555, 77)
            moved = self.registry.get_schedule_plan("sound", "2026-11")
            for send, message_id in ((self.bot.send_message, 41), (self.bot.send_photo, 46)):
                send.return_value = SimpleNamespace(
                    message_id=message_id, message_thread_id=77, is_topic_message=True,
                )
            result = asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), moved, 1001, LOG, 4096,
                approved_only=True, mode="text", png_data=b"png",
            ))
        self.assertEqual(result["message_ids"], [41])
        self.assertEqual(result["additional_publication"]["message_ids"], [46])
        self.assertEqual(self.bot.send_message.await_args.kwargs["message_thread_id"], 77)
        self.assertEqual(self.bot.send_photo.await_args.kwargs["message_thread_id"], 77)
        self.bot.edit_message_text.assert_not_awaited()
        self.assertFalse(result["moved"])
        self.assertCountEqual([call.args for call in self.bot.delete_message.await_args_list],
                              [(-1005555, 11), (-1005555, 16)])

        self.registry.set_schedule_publication_policy(1001, "sound", "switch", "replace")
        self.registry.set_group_thread(1001, "sound", -1005555, 88)
        moved = self.registry.get_schedule_plan("sound", "2026-11")
        selected = schedule_plan.publication_modes(self.service(), moved, "text", approved_only=True)
        self.assertEqual(selected, ("text",))
        self.assertIn("удалит прежнюю публикацию другого формата",
                      schedule_plan.publication_preview_action(self.service(), moved, selected))
        self.bot.send_photo.reset_mock()
        self.bot.send_message.return_value = SimpleNamespace(
            message_id=51, message_thread_id=88, is_topic_message=True,
        )
        self.bot.delete_message.reset_mock()
        replaced = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), moved, 1001, LOG, 4096,
            approved_only=True, mode="text",
        ))
        self.assertEqual(replaced["message_ids"], [51])
        self.assertNotIn("additional_publication", replaced)
        self.bot.send_photo.assert_not_awaited()
        self.assertCountEqual([call.args for call in self.bot.delete_message.await_args_list],
                              [(-1005555, 41), (-1005555, 46)])

    def test_replace_picture_with_new_text_only_after_sending(self):
        day = "2026-11-01"
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        png = BytesIO()
        Image.new("RGB", (200, 300)).save(png, format="PNG")
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=16))
        posted = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            approved_only=True, png_data=png.getvalue(),
        ))

        async def send_text(*args, **kwargs):
            self.bot.delete_message.assert_not_awaited()
            return SimpleNamespace(message_id=31)

        self.bot.send_message.side_effect = send_text
        switched = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), posted, 1001, LOG, 4096,
            approved_only=True,
        ))
        self.assertEqual(switched["message_ids"], [31])
        self.assertEqual(switched["publication_format"], "text")
        self.bot.edit_message_text.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(-1005555, 16)

    def test_photo_publication_keeps_long_notification_text_and_updates_all_parts(self):
        day = "2026-11-01"
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        self.registry.set_readiness_settings(
            1001, "sound",
            plan_title_template="📅" * 512 + "\nУведомления настроены.",
            plan_update_template="🔄" * 512 + "\nУведомления обновлены.",
        )
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=16))
        self.bot.edit_message_media = AsyncMock()
        buffer = BytesIO()
        Image.new("RGB", (200, 300)).save(buffer, format="PNG")

        def publish(current):
            return asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), current, 1001, LOG, 4096,
                approved_only=True, png_data=buffer.getvalue(),
            ))

        self.bot.send_message.side_effect = RuntimeError("continuation unavailable")
        with self.assertRaisesRegex(RuntimeError, "continuation unavailable"):
            publish(plan)
        self.bot.delete_message.assert_awaited_once_with(self.service()["group_chat_id"], 16)
        self.assertEqual(self.registry.get_schedule_plan("sound", "2026-11")["message_ids"], [])
        self.bot.send_message.side_effect = None

        posted = publish(plan)
        self.assertEqual(posted["message_ids"], [16, 11])
        self.assertEqual(self.bot.send_photo.await_args.kwargs["caption"], "📅" * 512)
        self.assertIn("Уведомления настроены.", self.bot.send_message.await_args.args[1])
        self.bot.send_photo.reset_mock()
        updated = publish(posted)
        self.assertEqual(updated["message_ids"], [16, 11])
        self.assertTrue(updated["publication_edited"])
        self.bot.send_photo.assert_not_awaited()
        self.assertEqual(
            self.bot.edit_message_media.await_args.kwargs["media"].caption, "🔄" * 512,
        )
        self.assertIn("Уведомления обновлены.", self.bot.edit_message_text.await_args.args[0])

    def test_oversized_png_is_published_and_updated_as_document(self):
        day = "2026-11-01"
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
        )
        self.registry.set_readiness_settings(
            1001, "sound", plan_title_template="График\nУведомления настроены.",
        )
        self.bot.send_photo = AsyncMock()
        self.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=16))
        self.bot.edit_message_media = AsyncMock()
        buffer = BytesIO()
        Image.new("RGB", (354, 10_000)).save(buffer, format="PNG")

        def publish(current):
            return asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), current, 1001, LOG, 4096,
                approved_only=True, png_data=buffer.getvalue(),
            ))

        posted = publish(plan)
        document = self.bot.send_document.await_args
        self.assertEqual(document.args[1].data, buffer.getvalue())
        self.assertEqual(document.kwargs["caption"], "График\nУведомления настроены.")
        self.assertEqual(posted["publication_format"], "png")
        self.assertTrue(publish(posted)["publication_edited"])
        self.assertEqual(self.bot.edit_message_media.await_args.kwargs["media"].type, "document")
        self.bot.send_document.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    def test_manual_publication_keeps_saved_sunday_after_window_change(self):
        day = "2026-11-01"
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
            approved_slot_days={day: {"звук": {"Алексей": 0}}},
        )
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=1)
        preview = schedule_plan.approved_publication_preview(self.registry, self.service(), plan)
        self.assertIn("🗓 01.11 (вс 01.11)", preview)

    def test_manual_publication_restores_legacy_fixed_day_in_range(self):
        day = "2026-11-01"
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-3, 1]}],
            slots={day: {"звук": ["Алексей"]}}, days={day: {"Алексей": -2}},
        )
        self.assertEqual(plan["approved_fixed_days"], {})
        preview = schedule_plan.approved_publication_preview(self.registry, self.service(), plan)
        self.assertIn("🗓 30.10 (пт)", preview)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        self.assertEqual(render.call_args.kwargs["style_days"], [[date(2026, 10, 30)]])

    def test_month_png_keeps_rehearsal_from_previous_month_in_its_own_column(self):
        day = "2026-11-01"
        self.registry.set_service_task_enabled(1001, "sound", "спевка", True)
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[
                {"name": "звук", "needed": 1, "max": 1},
                {"name": "спевка", "needed": 1, "max": 1, "day": -4},
            ],
            slots={day: {"звук": ["Алексей"], "спевка": ["Борис"]}},
            days={}, approved_slot_days={
                day: {"звук": {"Алексей": -2}, "спевка": {"Борис": -4}},
            },
        )
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        title, columns, blocks = render.call_args.args
        self.assertEqual(title, "НОЯБРЬ 2026")
        self.assertEqual(columns, [("ЗВУК", 2), ("", 1)])
        self.assertEqual(blocks, [
            (["пт 30.10\nвс 01.11", "ср 28.10"], [["(30.10)", "Алексей", "Борис"]]),
        ])
        preview = plain_text(schedule_plan.approved_publication_preview(
            self.registry, self.service(), plan,
        ))
        for value in ("Алексей", "Борис", "30.10", "28.10"):
            self.assertIn(value, preview)
        self.assertNotIn("спевка", preview)
        self.assertNotIn(f"{task_emoji('звук')} звук", preview)

        for task in ("звук", "спевка"):
            self.registry.set_service_task_schedule_label(1001, "sound", task, True)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [("ЗВУК", 2), ("СПЕВКА", 1)])
        self.assertEqual(blocks, [
            (["пт 30.10\nвс 01.11", "ср 28.10"], [["звук (30.10)", "Алексей", "Борис"]]),
        ])
        posted = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            approved_only=True, mode="text",
        ))
        self.assertIn(f"{task_emoji('спевка')} спевка", self.bot.send_message.await_args.args[1])
        self.assertEqual(posted["approved"], plan["approved"])
        self.registry.set_service_task_enabled(1001, "sound", "спевка", False)
        preview = plain_text(schedule_plan.approved_publication_preview(
            self.registry, self.service(), posted,
        ))
        self.assertNotIn("спевка", preview)
        self.assertNotIn("Борис", preview)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [("ЗВУК", 2)])
        self.assertNotIn("Борис", str(blocks))

    def test_month_png_identifies_each_date_in_multi_date_rehearsal_column(self):
        day = "2026-11-08"
        self.registry.set_service_task_enabled(1001, "sound", "спевка", True)
        self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[
                {"name": "звук", "needed": 1, "max": 1},
                {"name": "спевка", "needed": 1, "max": 3},
            ],
            slots={day: {"звук": ["Алексей"], "спевка": ["Алексей", "Борис", "Дмитрий"]}},
            days={}, approved_slot_days={
                day: {"спевка": {"Алексей": -4, "Борис": -4, "Дмитрий": 0}},
            },
        )
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        _, _, blocks = render.call_args.args
        self.assertEqual(render.call_args.kwargs["row_tasks"][0][1], ["спевка"] * 3)
        self.assertEqual(render.call_args.kwargs["row_days"][0][1],
                         [date(2026, 11, 4), date(2026, 11, 4), date(2026, 11, 8)])
        self.assertEqual(blocks[0][0], ["вс 08.11", "ср 04.11\nвс 08.11"])
        self.assertEqual(
            [row[2] for row in blocks[0][1]],
            ["Алексей (04.11)", "Борис (04.11)", "Дмитрий (08.11)"],
        )

    def test_month_png_preserves_two_people_with_the_same_name(self):
        day = "2026-11-01"
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        people = [
            {**person, "name": "Тёзка", "key": f"Тёзка · {person['telegram_id']}"}
            for person in self.people() if person["telegram_id"] in {501, 502}
        ]
        keys = [person["key"] for person in people]
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 2}],
            slots={day: {"звук": keys}}, days={},
        )
        with (
            unittest.mock.patch.object(self.registry, "readiness_people", return_value=people),
            unittest.mock.patch("bot.schedule_png.render_month_png") as render,
        ):
            schedule_plan.plan_png(self.registry, plan)
        _, _, blocks = render.call_args.args
        self.assertEqual(blocks[0][1], [["Тёзка"], ["Тёзка"]])

    def test_reimport_marks_cleaning_post_stale_when_staffing_requirement_changes(self):
        service_id, month, day = "office_cleaning", "2026-12", "2026-12-06"
        self.registry.set_group_chat(1001, service_id, -1005556, enabled=True)
        service = self.registry.get_service(service_id)
        task = service["name"]

        def import_plan(needed):
            return self.registry.import_excel_plan(
                1001, service_id, month, dates=[day],
                tasks=[{"name": task, "needed": needed, "max": 2}],
                slots={day: {task: ["Анна"]}}, days={},
            )

        plan = import_plan(1)
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, service, plan, 1001, LOG, 4096, approved_only=True,
        ))
        self.assertFalse(import_plan(1)["dirty"])
        changed = import_plan(2)
        self.assertTrue(changed["dirty"])
        self.assertEqual(changed["message_ids"], [11])
        self.assertNotIn("1 из 2", schedule_plan.approved_publication_preview(self.registry, service, changed))
        self.assertIn("1 из 2", schedule_plan.plan_text(
            service["name"], changed, schedule_plan.plan_summary(self.registry, changed, None), TZ,
        ))

    def test_office_png_shows_only_actual_days_from_excel(self):
        service_id, month = "office_cleaning", "2026-12"
        self.registry.set_group_chat(1001, service_id, -1005556, enabled=True)
        task = self.registry.get_service(service_id)["name"]
        roster = [
            ("2026-12-06", "Анна", -1), ("2026-12-13", "Борис", -3),
            ("2026-12-20", "Вера", -1), ("2026-12-27", "Галина", -1),
        ]
        plan = self.registry.import_excel_plan(
            1001, service_id, month, dates=[day for day, _, _ in roster],
            tasks=[{"name": task, "needed": 1, "max": 1}],
            slots={day: {task: [person]} for day, person, _ in roster}, days={},
            approved_slot_days={
                day: {task: {person: offset}} for day, person, offset in roster
            },
        )
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, service_id, date(2026, 12, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [(task.upper(), 1)])
        self.assertEqual(blocks, [
            (["5 дек."], [["Анна"]]), (["10 дек."], [["Борис"]]),
            (["19 дек."], [["Вера"]]), (["26 дек."], [["Галина"]]),
        ])
        self.assertEqual(render.call_args.kwargs["week_numbers"], [49, 50, 51, 52])
        self.assertTrue(render.call_args.kwargs["double_assignment_rows"])
        text = schedule_plan.approved_publication_preview(
            self.registry, self.registry.get_service(service_id), plan,
        )
        self.assertIn("🗓 10 дек.\n  • Борис", text)
        self.assertNotIn("13.12", text)

    def test_office_text_and_png_group_personal_date_and_range_in_january(self):
        service_id, month, day = "office_cleaning", "2027-01", "2027-01-10"
        self.registry.set_group_chat(1001, service_id, -1005556, enabled=True)
        self.registry.sync_service_rosters({service_id: [
            RosterMember("Анна", ()), RosterMember("Борис", ()),
        ]})
        self.registry.set_service_member_day(1001, service_id, "Анна", -3)
        task = self.registry.get_service(service_id)["name"]
        self.registry.set_readiness_settings(1001, service_id, people_needed=1, people_max=2)
        slots = {day: {task: ["Анна", "Борис"]}}
        plan = self.registry.save_schedule_draft(
            service_id, month, run_id=None, dates=[day],
            tasks=[{"name": task, "needed": 1, "max": 2, "window": [-1, 1], "default_day": -1}],
            slots=slots, last_served={},
        )
        service = self.registry.get_service(service_id)
        people = self.registry.readiness_people(service_id)
        opened_month = date(2027, 1, 1)

        def verify(text: str):
            self.assertIn("🗓 7 янв.\n  • Анна", text)
            self.assertIn("🗓 9–11 янв.\n  • Борис", text)
            self.assertNotIn("Анна —", text)

        verify(schedule_plan.month_overview(self.registry, 1001, service_id, opened_month))
        verify(schedule_plan.publication_text(service, plan, people))
        self.registry.approve_schedule_plan(
            1001, service_id, month, slots, chat_id=None, message_id=None,
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        approved = self.registry.get_schedule_plan(service_id, month)
        verify(schedule_plan.month_overview(self.registry, 1001, service_id, opened_month))
        verify(schedule_plan.approved_publication_preview(self.registry, service, approved))
        with (
            unittest.mock.patch("bot.schedule_png.render_month_png") as render,
            unittest.mock.patch("bot.schedule_style.load_schedule_style") as styles,
        ):
            schedule_plan.month_png(self.registry, service_id, opened_month)
        self.assertEqual(styles.call_args.args[1][0].layout, "single")
        self.assertEqual(render.call_args.kwargs["style_days"], [[date(2027, 1, 7)], [date(2027, 1, 9)]])
        _, _, blocks = render.call_args.args
        self.assertEqual(blocks, [
            (["7 янв."], [["Анна"]]),
            (["9–11 янв."], [["Борис"]]),
        ])
        self.assertEqual(render.call_args.kwargs["week_numbers"], [1, 1])
        self.assertTrue(render.call_args.kwargs["fit_dates_on_one_line"])

    def test_disabled_task_is_hidden_in_month_text_and_png_with_approved_assignment(self):
        service_id, month, day = "broadcast", "2027-01", "2027-01-10"
        hidden_task = "Аудиоверсия проповеди"
        self.registry.set_group_chat(1001, service_id, -1005556, enabled=True)
        self.registry.import_excel_plan(
            1001, service_id, month, dates=[day],
            tasks=[{"name": task, "needed": 1, "max": 1} for task in ("Компьютер", hidden_task)],
            slots={day: {"Компьютер": ["Анна"], hidden_task: ["Борис"]}}, days={},
        )
        self.registry.set_service_task_enabled(1001, service_id, hidden_task, False)
        opened_month = date(2027, 1, 1)
        service = self.registry.get_service(service_id)
        approved = self.registry.get_schedule_plan(service_id, month)
        self.assertEqual(approved["approved"][day][hidden_task], ["Борис"])
        for text in (
            schedule_plan.month_overview(self.registry, 1001, service_id, opened_month),
            schedule_plan.approved_publication_preview(self.registry, service, approved),
        ):
            self.assertIn("Анна", text)
            self.assertNotIn(hidden_task, text)
            self.assertNotIn("Борис", text)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, service_id, opened_month)
        _, _, blocks = render.call_args.args
        cells = [cell for _, rows in blocks for row in rows for cell in row]
        self.assertIn("Анна", cells)
        self.assertNotIn(hidden_task, cells)
        self.assertNotIn("Борис", cells)

    def test_month_png_labels_shifted_single_task_assignment(self):
        day = "2026-11-08"
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1}],
            slots={day: {"звук": ["Алексей"]}}, days={},
            approved_slot_days={day: {"звук": {"Алексей": -2}}},
        )
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [("ЗВУК", 1)])
        self.assertEqual(blocks, [(["пт 06.11\nвс 08.11"], [["Алексей (06.11)"]])])
        self.assertTrue(render.call_args.kwargs["double_assignment_rows"])
        self.registry.set_service_task_schedule_label(1001, "sound", "звук", True)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [("ЗВУК", 1)])
        self.assertEqual(blocks, [
            (["пт 06.11\nвс 08.11"], [["звук"], ["Алексей (06.11)"]]),
        ])

    def test_month_png_omits_disabled_dedicated_column(self):
        day = "2026-11-01"
        assigned = {"пироги": ["Вера"], "скатерти": ["Анна"],
                    "в смене": ["Ирина"], "старший": ["Ольга"]}
        self.registry.import_excel_plan(
            1001, "kitchen", "2026-11", dates=[day],
            tasks=[{"name": task, "needed": 1, "max": 1} for task in assigned],
            slots={day: assigned}, days={},
        )
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "kitchen", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [("КУХНЯ", 2)])
        self.assertEqual(blocks, [(["вс 01.11"], [
            ["", "Ольга"], ["", "Ирина"], ["", "Анна"], ["", "Вера"],
        ])])

    def test_month_png_uses_cached_assembly_notes_as_separate_rows(self):
        day = "2026-11-01"
        self.registry.import_excel_plan(
            1001, "assembly", "2026-11", dates=[day],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1}],
            slots={day: {"Ведущий": ["Алексей"]}}, days={},
        )
        self.registry.save_schedule_notes("current", "digest", [
            ["assembly", day, "Причастие", "После проповеди"],
            ["sound", day, "Проверка звука", ""],
            ["assembly", "2026-12-06", "Другой месяц", ""],
        ])
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(
                self.registry, "assembly", date(2026, 11, 1),
                schedule_source_key="current",
            )
        _, _, blocks = render.call_args.args
        self.assertEqual(blocks, [(["вс 01.11"], [
            ["", "Алексей"], ["* Причастие", "После проповеди"],
        ])])

    def test_topic_change_republishes_in_new_topic(self):
        """Ревью greptile к PR #88: тему чата сменили (/here) — график не
        правится в старой теме, а публикуется в новой; старый удаляется."""
        plan = self.draft()
        first = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertIsNone(first["thread_id"])
        self.registry.set_group_thread(1001, "sound", -1005555, 77)
        slots = first["slots"]
        slots["2026-11-29"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        # Смена темы — график «с правками», даже без правок людей.
        self.assertTrue(
            self.registry.get_schedule_plan("sound", "2026-11")["dirty"]
        )
        self.bot.send_message.return_value = SimpleNamespace(
            message_id=41, message_thread_id=77, is_topic_message=True,
        )
        moved = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.bot.edit_message_text.assert_not_awaited()
        self.assertEqual(
            self.bot.send_message.await_args.kwargs["message_thread_id"], 77
        )
        self.bot.delete_message.assert_awaited_with(-1005555, 11)
        self.assertEqual(
            (moved["message_ids"], moved["thread_id"]), ([41], 77)
        )
        self.assertFalse(moved["dirty"])
        # Дальше — правка в новой теме.
        slots = moved["slots"]
        slots["2026-11-22"]["звук"] = ["Алексей"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.assertEqual(
            self.bot.edit_message_text.await_args.kwargs["message_id"], 41
        )

    def test_closed_topic_saves_actual_topic(self):
        """Тема закрыта — график ушёл в общую: записана фактическая тема
        (по ответу Telegram) и выбранная; дальше — правка, а не новая
        публикация каждый раз; ответ — туда, где лежит график."""
        self.registry.set_group_thread(1001, "sound", -1005555, 88)
        # Ответ Telegram без темы — сообщение в общей теме.
        self.bot.send_message.return_value = SimpleNamespace(message_id=51)
        plan = self.draft()
        published = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertEqual(
            (published["thread_id"], published["target_thread_id"]), (None, 88)
        )
        self.assertFalse(published["moved"])
        self.assertFalse(published["dirty"])
        slots = published["slots"]
        slots["2026-11-29"]["звук"] = ["Борис"]
        changed = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        self.bot.send_message.reset_mock()
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.assertEqual(
            self.bot.edit_message_text.await_args.kwargs["message_id"], 51
        )
        reply = self.bot.send_message.await_args
        self.assertNotIn("message_thread_id", reply.kwargs)
        # Выбрали другую тему — график «не на месте», статус на экране.
        self.registry.set_group_thread(1001, "sound", -1005555, 99)
        moved = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertTrue(moved["moved"])
        summary = schedule_plan.plan_summary(self.registry, moved, self.run)
        self.assertIn(
            "📍 Сменился чат или тема служения",
            schedule_plan.plan_text("ЗВУК", moved, summary, TZ),
        )

    def test_deleted_topic_does_not_stay_moved(self):
        """Тема удалена: отправка уходит в общую и сбрасывает тему
        служения — график «на месте», дальше правка, не новая публикация."""
        from aiogram.exceptions import TelegramBadRequest

        self.registry.set_group_thread(1001, "sound", -1005555, 66)

        async def send(chat_id, text, **kwargs):
            if kwargs.get("message_thread_id"):
                raise TelegramBadRequest(
                    method=unittest.mock.MagicMock(),
                    message="Bad Request: message thread not found",
                )
            return SimpleNamespace(message_id=61)

        self.bot.send_message.side_effect = send
        published = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), self.draft(), 1001, LOG,
            4096,
        ))
        self.assertIsNone(self.service()["group_thread_id"])
        self.assertEqual(
            (published["thread_id"], published["target_thread_id"]),
            (None, None),
        )
        self.assertFalse(published["moved"])
        # Запись без выбранной темы (до этой правки) — по фактической.
        self.assertEqual(
            schedule_plan.plan_target_thread({"thread_id": 5}), 5
        )

    def test_topic_changed_during_publication(self):
        """/here во время публикации: записана тема отправки, график
        «не на месте» — следующее утверждение опубликует его в новой."""
        self.registry.set_group_thread(1001, "sound", -1005555, 70)
        service = self.service()

        async def send(chat_id, text, **kwargs):
            # Пока сообщение уходит, админ выбрал другую тему.
            self.registry.set_group_thread(1001, "sound", -1005555, 71)
            return SimpleNamespace(
                message_id=81, message_thread_id=70, is_topic_message=True,
            )

        self.bot.send_message.side_effect = send
        published = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, service, self.draft(), 1001, LOG, 4096,
        ))
        self.assertEqual(
            (published["thread_id"], published["target_thread_id"]), (70, 70)
        )
        self.assertTrue(published["moved"])

    def test_max_changes_count_namesakes_and_keep_the_display_order(self):
        day = "2026-11-08"
        before = {day: {"звук": ["Анна", "Борис", "Анна", "Вера"]}}
        after = {day: {"звук": ["Анна", "Глеб", "Вера", "Вера"]}}
        self.assertEqual(schedule_plan.plan_changes(before, after, {}), [
            "• 08.11 Анна → Глеб", "• 08.11 Борис → Вера",
        ])
        self.assertEqual(schedule_plan.plan_changes(before, {}, {}), [
            "• 08.11 Анна → никого", "• 08.11 Борис → никого", "• 08.11 Анна → никого", "• 08.11 Вера → никого",
        ])
        one = {day: {"звук": ["Анна"]}}
        two = {day: {"звук": ["Анна", "Анна"]}}
        self.assertEqual(schedule_plan.plan_changes(one, two, {}), ["• 08.11 добавлен — Анна"])
        self.assertEqual(schedule_plan.plan_changes(two, one, {}), ["• 08.11 удалён — Анна"])

    def test_change_lines_format(self):
        names = {"f": "Филипп", "d": "Денис", "a": "Анна"}
        self.assertEqual(
            schedule_plan.plan_changes(
                {"2026-11-08": {"Уборка": ["d"]}},
                {"2026-11-08": {"Уборка": ["f"]}}, names,
            ),
            ["• 08.11 Денис → Филипп"],
        )
        self.assertEqual(
            schedule_plan.plan_changes(
                {"2026-11-08": {"звук": ["d"], "сборка": ["a"]}},
                {"2026-11-08": {"звук": ["d", "f"], "сборка": []}}, names,
            ),
            ["• 08.11 «звук»: добавлен — Филипп", "• 08.11 «сборка»: Анна → никого"],
        )
        self.assertEqual(
            schedule_plan.plan_changes(
                {"2026-11-08": {"звук": ["d", "f", "a"]}},
                {"2026-11-08": {"звук": ["f"]}}, names,
            ),
            ["• 08.11 удалён — Денис", "• 08.11 удалён — Анна"],
        )

    def test_excel_missing_sunday_counts_headers_before_grouping_shifted_tasks(self):
        self.registry.set_service_task_enabled(1001, "sound", "спевка", True)
        self.registry.set_service_task_day(1001, "sound", "спевка", -4)
        rehearsal = event(date(2026, 10, 28), ("спевка", "Алексей"))
        sunday = "2026-11-01"
        loaded = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, [rehearsal])
        self.assertIn(sunday, loaded["missing_dates"])
        self.assertEqual(loaded["slots"][sunday]["спевка"], ["Алексей"])
        loaded = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, [
            rehearsal, event(date(2026, 11, 1)),
        ])
        self.assertNotIn(sunday, loaded["missing_dates"])

        for task in ("звук", "сборка"):
            self.registry.set_service_task_enabled(1001, "sound", task, False)
        loaded = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, [rehearsal])
        self.assertNotIn(sunday, loaded["missing_dates"])

        new_task = "новая задача"
        loaded = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, [
            rehearsal, event(date(2026, 11, 8), (new_task, "Борис")),
        ], discover_tasks=True)
        self.assertIn(sunday, loaded["missing_dates"])
        self.assertNotIn("2026-11-08", loaded["missing_dates"])
        self.assertEqual(loaded["slots"][sunday]["спевка"], ["Алексей"])
        self.assertEqual(loaded["slots"]["2026-11-08"][new_task], ["Борис"])

    def test_excel_plan_round_trip_with_task_day(self):
        self.registry.set_service_task_day(1001, "sound", "сборка", -4)
        events = [
            event(date(2026, 11, 8), ("звук", "Алексей")),
            event(date(2026, 11, 4), ("сборка", "Дмитрий")),
            event(date(2026, 11, 15), ("сборка", "Незнакомец")),
        ]
        loaded = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, events)
        self.assertEqual(loaded["slots"]["2026-11-08"]["звук"], ["Алексей"])
        # Среда — в своё воскресенье; в воскресенье — разовый день.
        self.assertEqual(loaded["slots"]["2026-11-08"]["сборка"], ["Дмитрий"])
        self.assertEqual(loaded["slots"]["2026-11-15"]["сборка"], ["Незнакомец"])
        self.assertEqual(loaded["days"], {
            "2026-11-08": {
                schedule_plan.task_day_key("Алексей", "звук"): 0,
                schedule_plan.task_day_key("Дмитрий", "сборка"): -4,
            },
            "2026-11-15": {schedule_plan.task_day_key("Незнакомец", "сборка"): 0}
        })
        self.assertIn("Незнакомец", loaded["unbound"])
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=loaded["dates"],
            tasks=loaded["tasks"], slots=loaded["slots"], days=loaded["days"],
        )
        self.assertEqual(plan["source"], "excel")
        self.assertFalse(plan["dirty"])
        rendered = schedule_plan.plan_text(
            "ЗВУК", plan,
            schedule_plan.plan_summary(self.registry, plan, None), TZ,
        )
        self.assertIn("📋 ЗВУК › График › Excel › ноябрь 2026", rendered)
        self.assertNotIn("Ответили", rendered)
        # Обратно — события для напоминаний: среда — своей датой.
        back = {
            item.event_date: sorted((a.task, a.name) for a in item.assignments)
            for item in schedule_plan.plan_events(plan, self.people())
        }
        self.assertEqual(back[date(2026, 11, 4)], [("сборка", "Дмитрий")])
        self.assertEqual(back[date(2026, 11, 8)], [("звук", "Алексей")])
        self.assertEqual(back[date(2026, 11, 15)], [("сборка", "Незнакомец")])
        self.registry.set_service_task_day(1001, "sound", "сборка", None)
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        back = {
            item.event_date: sorted((a.task, a.name) for a in item.assignments)
            for item in schedule_plan.plan_events(plan, self.people())
        }
        self.assertEqual(back[date(2026, 11, 4)], [("сборка", "Дмитрий")])
        self.assertEqual(back[date(2026, 11, 8)], [("звук", "Алексей")])
        self.registry.set_service_task_day(1001, "sound", "сборка", -4)
        # Разные дни у людей одной задачи — у каждого свой, как в файле.
        mixed = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, [
            event(date(2026, 11, 18), ("сборка", "Дмитрий")),
            event(date(2026, 11, 22), ("сборка", "Алексей")),
        ])
        self.assertEqual(
            mixed["slots"]["2026-11-22"]["сборка"], ["Дмитрий", "Алексей"]
        )
        self.assertEqual(mixed["days"], {
            "2026-11-22": {
                schedule_plan.task_day_key("Алексей", "сборка"): 0,
                schedule_plan.task_day_key("Дмитрий", "сборка"): -4,
            }
        })
        # Новый опрос пересчитывает рабочую копию, итоговым остаётся Excel,
        # пока не утвердят.
        draft = self.draft()
        self.assertEqual(draft["source"], "poll")
        self.assertEqual(draft["approved"], plan["approved"])
        self.assertTrue(draft["dirty"])
        # Разовый день одной задачи не сдвигает другие задачи человека той
        # же недели: сборка в воскресенье, звук (вс −4) — в среду.
        self.registry.set_service_task_day(1001, "sound", "звук", -4)
        both = schedule_plan.excel_plan(self.registry, "sound", 2026, 11, [
            event(date(2026, 11, 22), ("сборка", "Алексей")),
            event(date(2026, 11, 18), ("звук", "Алексей")),
        ])
        imported = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=both["dates"],
            tasks=both["tasks"], slots=both["slots"], days=both["days"],
        )
        back = {
            item.event_date: sorted((a.task, a.name) for a in item.assignments)
            for item in schedule_plan.plan_events(imported, self.people())
        }
        self.assertEqual(back[date(2026, 11, 18)], [("звук", "Алексей")])
        self.assertEqual(back[date(2026, 11, 22)], [("сборка", "Алексей")])
        changed = self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-22", "Алексей", -2,
            task="сборка",
        )
        self.assertEqual(
            changed["days"]["2026-11-22"][schedule_plan.task_day_key("Алексей", "звук")],
            -4,
        )
        self.assertEqual(changed["approved_days"], imported["approved_days"])
        self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-22", "Алексей", 0,
            task="сборка",
        )
        # Правка графика день задачи сохраняет; день на дату его заменяет.
        key = schedule_plan.task_day_key("Алексей", "сборка")
        edited = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", imported["slots"],
        )
        self.assertEqual(edited["days"]["2026-11-22"], both["days"]["2026-11-22"])
        slots = imported["slots"]
        slots["2026-11-22"]["сборка"] = []
        edited = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertEqual(edited["days"]["2026-11-22"], {
            schedule_plan.task_day_key("Алексей", "звук"): -4,
        })
        slots["2026-11-22"]["сборка"] = ["Алексей"]
        self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        with closing(sqlite3.connect(self.registry.path)) as connection, \
                connection:
            connection.execute(
                "UPDATE schedule_plans SET days_json = ? WHERE month = ?",
                (json.dumps({"2026-11-22": {key: 0}}), "2026-11"),
            )
        edited = self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-22", "Алексей", -1,
        )
        self.assertEqual(edited["days"]["2026-11-22"], {"Алексей": -1})
        # Снят со сборки, но остался в звуке — день сборки уходит.
        slots["2026-11-22"]["звук"] = ["Алексей"]
        self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        with closing(sqlite3.connect(self.registry.path)) as connection, \
                connection:
            connection.execute(
                "UPDATE schedule_plans SET days_json = ? WHERE month = ?",
                (json.dumps({"2026-11-22": {key: 0}}), "2026-11"),
            )
        self.registry.set_service_member_tasks(1001, "sound", "Алексей", ["звук"])
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(plan["slots"]["2026-11-22"]["звук"], ["Алексей"])
        self.assertNotIn("2026-11-22", plan["days"])
        self.registry.set_service_task_day(1001, "sound", "звук", None)

    def test_week_bundles_from_task_flag_and_member(self):
        # Алексей — звук и сборка; связка у служения: звук + сборка.
        with self.assertRaises(ValueError):
            self.registry.set_service_task_same_week(1001, "sound", "нет", True)
        self.registry.set_service_task_same_week(1001, "sound", "звук", True)
        self.registry.set_service_task_same_week(1001, "sound", "сборка", True)
        flags = {
            task["name"]: task["same_week"]
            for task in self.registry.list_service_tasks("sound")
        }
        self.assertEqual(flags, {"звук": True, "сборка": True, "спевка": False})
        plan = self.draft()
        # Связка не разрешает две задачи в один фактический день.
        for day in plan["dates"]:
            assigned = [
                person for people in plan["slots"][day].values()
                for person in people
            ]
            self.assertEqual(len(assigned), len(set(assigned)))
        # В разные дни одной недели связка собирается: звук в воскресенье,
        # сборка в среду перед ним.
        self.registry.set_service_task_day(1001, "sound", "сборка", -4)
        plan = self.draft()
        self.assertEqual(
            (plan["slots"]["2026-11-01"]["звук"],
             plan["slots"]["2026-11-01"]["сборка"]),
            (["Алексей"], ["Алексей"]),
        )
        self.assertEqual(
            schedule_plan.slot_offset(
                plan, None, "2026-11-01", "сборка"
            ),
            -4,
        )
        self.registry.set_service_task_day(1001, "sound", "сборка", None)
        plan = self.draft()
        # Правка графика: убранного со второй задачи связки можно вернуть
        # — задача из его связки не «занятость».
        edited = {**plan, "slots": {
            **plan["slots"],
            "2026-11-01": {"звук": ["Алексей"], "сборка": [], "спевка": []},
        }}
        summary = readiness.summarize(self.registry, self.run, with_plan=False)
        self.assertEqual(
            summary.bundles, {"Алексей": frozenset({"звук", "сборка"})}
        )
        self.assertEqual(
            schedule_plan.busy_on(edited, "2026-11-01", "сборка", summary.bundles),
            {},
        )
        self.assertEqual(
            schedule_plan.busy_on(edited, "2026-11-01", "сборка"),
            {"Алексей": "звук"},
        )
        self.assertIn(
            "Алексей",
            sum(schedule_plan.candidates(edited, summary, "2026-11-01", "сборка"), []),
        )
        # Личная настройка главнее: «не связывать».
        with self.assertRaises(ValueError):
            self.registry.set_service_member_week_tasks(
                1001, "sound", "Алексей", ["звук"]
            )
        self.registry.set_service_member_week_tasks(1001, "sound", "Алексей", [])
        alex_person = next(p for p in self.people() if p["name"] == "Алексей")
        self.assertEqual(alex_person["week_tasks"], [])
        plan = self.draft()
        for day in plan["dates"]:
            self.assertFalse(
                "Алексей" in plan["slots"][day]["звук"]
                and "Алексей" in plan["slots"][day]["сборка"]
            )
        self.registry.set_service_member_week_tasks(1001, "sound", "Алексей", None)
        self.assertIsNone(
            next(p for p in self.people() if p["name"] == "Алексей")["week_tasks"]
        )
        # Нагрузка: связка в дату — одно воскресенье.
        self.assertEqual(
            schedule_plan.served_dates(
                {"2026-11-01": {"звук": ["Алексей"], "сборка": ["Алексей"]}}
            ),
            {"Алексей": ["2026-11-01"]},
        )

    def test_removing_all_member_tasks_keeps_member_out_of_plan(self):
        plan = self.draft()
        slots = plan["slots"]
        slots["2026-11-01"]["сборка"] = ["Глеб"]
        slots["2026-11-08"]["звук"] = ["Глеб"]
        self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-08", "Глеб", -1
        )
        # Глеб только в привязках («сборка»); сняли сначала одну задачу —
        # уходит только из неё.
        self.registry.set_service_member_tasks(1001, "sound", "Глеб", ["звук"])
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertNotIn("Глеб", plan["slots"]["2026-11-01"]["сборка"])
        self.assertIn("Глеб", plan["slots"]["2026-11-08"]["звук"])
        self.assertEqual(plan["days"], {"2026-11-08": {"Глеб": -1}})
        # Все задачи сняты: в составе, но не в графике и без привязок.
        self.assertEqual(
            self.registry.set_service_member_tasks(1001, "sound", "Глеб", []),
            [],
        )
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertNotIn(
            "Глеб",
            [key for tasks in plan["slots"].values()
             for people in tasks.values() for key in people],
        )
        self.assertEqual(plan["days"], {})
        gleb = next(
            m for m in self.registry.list_service_members("sound")
            if m["name"] == "Глеб"
        )
        self.assertEqual(gleb["tasks"], [])
        self.assertEqual(
            [p["tasks"] for p in self.people() if p["name"] == "Глеб"], [[]]
        )
        # Пересчёт его тоже не ставит.
        self.assertNotIn("Глеб", [
            key for tasks in self.draft()["slots"].values()
            for people in tasks.values() for key in people
        ])

    def test_member_edits_and_removal_keep_plan_and_contacts_consistent(self):
        plan = self.draft()
        slots = plan["slots"]
        slots["2026-11-01"]["звук"] = ["Борис"]
        self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        # Задачи Алексея заданы в боте: график не возвращает снятую задачу.
        self.registry.set_service_member_tasks(1001, "sound", "Алексей", ["сборка"])
        self.registry.ensure_member_contacts("sound", {"звук": ["Алексей"]})
        alex = next(
            person for person in self.people() if person["name"] == "Алексей"
        )
        self.assertEqual(alex["tasks"], ["сборка"])
        # Человек только из графика получает запись состава.
        self.registry.set_service_member_tasks(1001, "sound", "Олег", ["звук"])
        self.assertIn(
            "Олег",
            [item["name"] for item in self.registry.list_service_members("sound")],
        )
        # Убранный из состава уходит и из рабочей копии графика — вместе
        # с разовым днём.
        self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-01", "Борис", -1
        )
        self.registry.remove_service_member(1001, "sound", "Борис")
        self.assertEqual(
            self.registry.get_schedule_plan("sound", "2026-11")["days"], {}
        )
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertNotIn(
            "Борис",
            [key for tasks in plan["slots"].values()
             for people in tasks.values() for key in people],
        )
        # «Списки» Excel убранного не возвращают (решение 12).
        roster = {"sound": [
            RosterMember("Алексей", ("звук", "сборка")),
            RosterMember("Борис", ("звук",)),
        ]}
        self.registry.sync_service_rosters(roster)
        names = [m["name"] for m in self.registry.list_service_members("sound")]
        self.assertNotIn("Борис", names)
        # Добавили в боте снова — «Списки» снова его ведут.
        self.registry.bind_service_member(1001, "sound", "Борис", 5005)
        self.registry.sync_service_rosters(roster)
        boris = next(
            m for m in self.registry.list_service_members("sound")
            if m["name"] == "Борис"
        )
        self.assertTrue(boris["in_list"])

    def test_service_without_tasks_is_one_task(self):
        self.registry.sync_service_rosters({"books": [
            RosterMember("Анна", ()), RosterMember("Вера", ()),
            RosterMember("Галя", ()),
        ]})
        name = self.registry.get_service("books")["name"]
        people = self.registry.readiness_people("books")
        self.assertEqual({tuple(item["tasks"]) for item in people}, {(name,)})
        # Пропавший из «Списков» в служение без задач не попадает.
        self.registry.sync_service_rosters({"books": [
            RosterMember("Анна", ()), RosterMember("Вера", ()),
        ]})
        gone = next(
            item for item in self.registry.readiness_people("books")
            if item["name"] == "Галя"
        )
        self.assertEqual(gone["tasks"], [])
        self.registry.sync_service_rosters({"books": [
            RosterMember("Анна", ()), RosterMember("Вера", ()),
            RosterMember("Галя", ()),
        ]})
        self.registry.set_readiness_settings(
            1001, "books", people_needed=1, people_max=2
        )
        tasks = self.registry.plan_tasks("books")
        self.assertEqual(
            [(task["name"], task["needed"], task["max"], task["position"])
             for task in tasks],
            [(name, 1, 2, "s")],
        )
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("books", 2026, 11),
            None, LOG,
        ))
        # Служение без задач: люди сразу под датой, без названия служения.
        summary = schedule_plan.plan_summary(self.registry, plan, None)
        text = schedule_plan.plan_text("УБОРКА", plan, summary, TZ)
        self.assertIn("📋 УБОРКА › График › Авто › ноябрь 2026", text)
        self.assertNotIn(f"  {task_emoji(name)} {name}", text)
        self.assertIn("🗓 01.11\n  • ", text)
        published = schedule_plan.publication_text(
            self.registry.get_service("books"), plan,
            self.registry.readiness_people("books"),
        )
        self.assertNotIn(f"{name}:", published)
        overview = schedule_plan.month_overview(
            self.registry, 1001, "books", date(2026, 11, 1),
        )
        self.assertIn("🗓 01.11\n  • ", overview)
        self.assertNotIn(name, overview)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "books", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [(name.upper(), 1)])
        self.assertTrue(all(name not in row for _, rows in blocks for row in rows))
        counts = [len(plan["slots"][day][name]) for day in plan["dates"]]
        # Без опроса свободны все: минимум закрыт везде, место сверх
        # минимума — только без служения подряд (трое на 2 места в неделю).
        self.assertTrue(all(1 <= count <= 2 for count in counts))
        self.assertIn(2, counts)
        for days in schedule_plan.served_dates(plan["slots"]).values():
            for earlier, later in zip(days, days[1:]):
                self.assertGreater(
                    (date.fromisoformat(later) - date.fromisoformat(earlier)).days, 7
                )
        load = [len(days) for days in schedule_plan.served_dates(plan["slots"]).values()]
        self.assertLessEqual(max(load) - min(load), 1)
        with self.assertRaises(ValueError):
            self.registry.set_readiness_settings(
                1001, "books", people_needed=3, people_max=2
            )
        # Выпавший из «Списков» и возвращённый «➕ В состав» — снова в нём.
        self.registry.sync_service_rosters({"books": [
            RosterMember("Анна", ()), RosterMember("Вера", ()),
        ]})
        self.registry.bind_service_member(
            1001, "books", "Галя", 909, from_readiness=True
        )
        galya = next(
            item for item in self.registry.readiness_people("books")
            if item["name"] == "Галя"
        )
        self.assertEqual(galya["tasks"], [name])
        # Переименование служения — задача графика вслед, правки целы.
        first_day, second_day = plan["dates"][:2]
        first_person = plan["slots"][first_day][name][0]
        second_person = plan["slots"][second_day][name][0]
        self.registry.set_schedule_day(
            1001, "books", plan["month"], first_day, first_person,
            -2, task=name,
        )
        self.registry.set_schedule_day(
            1001, "books", plan["month"], second_day, second_person, -1,
        )
        plan = self.registry.set_schedule_day(
            1001, "books", plan["month"], second_day, second_person,
            None, task=name,
        )
        with closing(sqlite3.connect(self.registry.path)) as connection:
            connection.execute(
                "UPDATE services SET name = 'Уборка' WHERE id = 'books'"
            )
            connection.commit()
        self.registry.approve_schedule_plan(
            1001, "books", plan["month"], plan["slots"],
            chat_id=None, message_id=None, days=plan["days"],
        )
        renamed = schedule_plan.sync_implicit_task(self.registry, plan)
        self.assertEqual(renamed["tasks"][0]["name"], "Уборка")
        self.assertEqual(
            renamed["days"][first_day][schedule_plan.task_day_key(first_person, "Уборка")],
            -2,
        )
        self.assertIsNone(
            renamed["days"][second_day][schedule_plan.task_day_key(second_person, "Уборка")]
        )
        self.assertEqual(renamed["days"][second_day][second_person], -1)
        self.assertIn(
            schedule_plan.task_day_key(first_person, name),
            renamed["approved_days"][first_day],
        )
        # Опубликован со старым названием — смена названия публикуется
        # одной строкой.
        self.assertTrue(renamed["dirty"])
        self.assertEqual(
            schedule_plan.plan_changes(renamed["approved"], renamed["slots"], {}),
            [f"• Задача «{name}» теперь называется «Уборка»"],
        )
        # Несколько задач: выключили одну, включили другую — не
        # переименование.
        swap = schedule_plan.plan_changes(
            {"2026-11-01": {"звук": ["А"], "сборка": ["Б"]}},
            {"2026-11-01": {"звук": ["А"], "спевка": ["Б"]}},
            {},
        )
        self.assertNotIn("теперь называется", " ".join(swap))
        self.assertEqual(
            renamed["slots"][plan["dates"][0]]["Уборка"],
            plan["slots"][plan["dates"][0]][name],
        )

    @unittest.mock.patch(
        "bot.service_registry._current_month", return_value="2026-10"
    )
    def test_day_window_and_personal_day_in_texts(self, _month):
        self.assertEqual(
            schedule_plan.day_label("2026-11-01", (-1, 1)),
            "01.11 (сб 31.10 – пн 02.11)",
        )
        self.assertEqual(schedule_plan.day_label("2026-11-01"), "01.11")
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=1)
        with self.assertRaises(ValueError):
            self.registry.set_readiness_settings(1001, "sound", day_from=1)
        self.registry.set_service_member_day(1001, "sound", "Алексей", -3)
        plan = self.draft()
        self.assertEqual(
            schedule_plan.slot_offset(
                plan, {"key": "Борис"}, "2026-11-01", "звук"
            ),
            -1,
        )
        plan["slots"]["2026-11-01"] = {"звук": ["Алексей"], "сборка": []}
        summary = readiness.summarize(self.registry, self.run, with_plan=False)
        text = schedule_plan.plan_text(
            "ЗВУК", plan, summary, TZ, schedule_plan.window_of(self.registry, "sound")
        )
        # У единственного на дату свой день — общий период не показывается.
        self.assertIn(
            "🗓 Неделя 26.10–01.11\n  сб 31.10\n    🎚️ звук",
            text,
        )
        self.assertIn("      • Алексей° (чт 05.11)", text)
        # Рядом служит Глеб без своего дня — период для него показывается.
        self.assertIn(
            "🗓 Неделя 02.11–08.11\n  сб 07.11", text
        )
        published = schedule_plan.publication_text(
            self.service(), plan, self.people(), (-1, 1)
        )
        self.assertIn(
            "📅 График Звук на ноябрь 2026 утверждён\n\n"
            "🗓 Неделя 26.10–01.11\n  сб 31.10\n    🎚️ звук\n"
            "      • \x00", published,
        )
        self.assertIn(" (чт 29.10)", published)
        self.assertIn(
            "\n    🧰 сборка: —\n\n🗓 Неделя 02.11–08.11\n"
            "  сб 07.11", published
        )

        # Заголовок — свой шаблон из «📝 Тексты».
        self.registry.set_readiness_settings(
            1001, "sound",
            plan_title_template="График {service_name} на {month} подготовлен",
        )
        self.registry.set_readiness_phrase(1001, "sound", "empty", "пока никого")
        custom = schedule_plan.publication_text(
            self.service(), plan, self.people(), (-1, 1),
            self.registry.get_readiness_settings("sound"),
        )
        self.assertTrue(custom.startswith(
            "График Звук на ноябрь 2026 подготовлен\n\n"
            "🗓 Неделя 26.10–01.11"
        ))
        self.assertIn("🧰 сборка: пока никого", custom)
        for bad in ("{deadline}", "{status}"):
            with self.assertRaises(ValueError):
                self.registry.set_readiness_settings(
                    1001, "sound", plan_title_template=bad
                )
        with self.assertRaises(ValueError):
            self.registry.set_readiness_phrase(1001, "sound", "empty", "две\nстроки")
        self.assertIn("\x00 (чт 05.11)", published)
        self.registry.set_service_member_day(1001, "sound", "Алексей", None)
        alex = next(p for p in self.people() if p["name"] == "Алексей")
        self.assertIsNone(alex["day_offset"])
        # Утверждён, затем сменились дни — «с правками», в публикации строка.
        plan = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", plan["slots"]
        )
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertFalse(self.registry.get_schedule_plan("sound", "2026-11")["dirty"])
        self.registry.set_readiness_settings(1001, "sound", day_from=0, day_to=0)
        changed = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertTrue(changed["dirty"])
        self.assertIn(
            "• Изменены дни служения",
            schedule_plan.publication_text(self.service(), changed, self.people()),
        )
        asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), changed, 1001, LOG, 4096,
        ))
        self.assertFalse(self.registry.get_schedule_plan("sound", "2026-11")["dirty"])
        self.registry.set_service_member_day(1001, "sound", "Борис", 0)
        self.assertTrue(self.registry.get_schedule_plan("sound", "2026-11")["dirty"])

    def test_window_shortages_only_on_admin_screens_and_existing_png_rows(self):
        day = "2026-11-15"
        for service_id, task, expected in (
            ("sound", "звук", "14.11 (сб) – 16.11 (пн)"),
            ("office_cleaning", self.registry.get_service("office_cleaning")["name"], "14–16 нояб."),
        ):
            with self.subTest(service=service_id):
                people = self.registry.readiness_people(service_id)
                service = self.registry.get_service(service_id)
                plan = self.registry.import_excel_plan(
                    1001, service_id, "2026-11", dates=[day],
                    tasks=[{"name": task, "window": [-1, 1], "default_day": -1, "needed": 2, "max": 2}],
                    slots={day: {task: ["Алексей"]}}, days={},
                )
                telegram = schedule_plan.publication_text(service, plan, people, update=False)
                max_body = schedule_plan.max_approved_range_text(self.registry, plan, people)
                excel = "\n".join(schedule_plan.excel_preview_lines(plan, people, (-1, 1)))
                for text in telegram, max_body, excel:
                    self.assertIn("🗓 " + expected, text)
                    self.assertNotIn("⚠️ 1 из 2", text)
                overview = schedule_plan.month_overview(self.registry, 1001, service_id, date(2026, 11, 1))
                self.assertIn("⚠️ 1 из 2", overview)
                with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
                    schedule_plan.plan_png(self.registry, plan)
                self.assertIn("⚠️ 1 из 2", str(render.call_args.args[2]))

    def test_window_preview_keeps_fixed_and_flexible_dates_in_publication_format(self):
        day = "2026-12-20"
        plan = {
            "month": "2026-12", "dates": [day], "service_id": "sound", "approved": None,
            "tasks": [{"name": "звук", "needed": 1, "window": [-3, 1]}],
            "slots": {day: {"звук": ["Анна", "Борис"]}}, "days": {day: {"Анна": -5}},
        }
        published = schedule_plan.publication_text(self.service(), plan, [])
        lines = schedule_plan.excel_preview_lines(plan, [], (-3, 1))
        for label in "15.12 (вт)", "17.12 (чт) – 21.12 (пн)":
            self.assertIn("🗓 " + label, lines)
            self.assertIn(" — " + label, published)

    def test_range_graph_uses_individual_days_or_window(self):
        plan = {
            "tasks": [{"name": "уборка", "needed": 1, "window": [-3, 1]}],
            "slots": {"2026-12-20": {"уборка": ["Анна"]}},
            "days": {},
        }
        people = {
            "Анна": {"key": "Анна", "day_offset": -5},
            "Борис": {"key": "Борис", "day_offset": None},
        }
        mark = lambda *_: ""
        names = {key: key for key in people}
        lines = schedule_plan.plan_day_lines(
            plan, "2026-12-20", people, names, (-3, 1), mark,
        )
        self.assertEqual(lines, ["🗓 15.12 (вт)", "  • Анна"])
        plan["slots"]["2026-12-20"]["уборка"] = ["Борис"]
        lines = schedule_plan.plan_day_lines(
            plan, "2026-12-20", people, names, (-3, 1), mark,
        )
        self.assertEqual(lines, [
            "🗓 17.12 (чт) – 21.12 (пн)", "  • Борис",
        ])
        plan["slots"]["2026-12-20"]["уборка"] = ["Анна", "Борис"]
        lines = schedule_plan.plan_day_lines(
            plan, "2026-12-20", people, names, (-3, 1), mark,
        )
        self.assertEqual(lines, [
            "🗓 К воскресенью 20.12",
            "  • Анна — 15.12 (вт)",
            "  • Борис — 17.12 (чт) – 21.12 (пн)",
        ])

    def test_published_fixed_day_snapshot_survives_member_changes(self):
        self.registry.set_service_member_day(1001, "sound", "Алексей", -3)
        plan = self.draft()
        plan["slots"]["2026-11-01"] = {"звук": ["Алексей"], "сборка": []}
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None, days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        published = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(
            published["approved_fixed_days"]["2026-11-01"]["звук"]["Алексей"],
            -3,
        )

    def test_fixed_day_snapshot_is_cleared_on_cancel_and_excel_import(self):
        self.registry.set_service_member_day(1001, "sound", "Алексей", 0)
        plan = self.draft()
        plan["slots"]["2026-11-01"] = {"звук": ["Алексей"], "сборка": []}
        people = self.people()
        fixed_days = schedule_plan.approved_fixed_days(plan, people)
        self.assertEqual(fixed_days["2026-11-01"]["звук"]["Алексей"], 0)

        def approve():
            return self.registry.approve_schedule_plan(
                1001, "sound", "2026-11", plan["slots"],
                chat_id=None, message_id=None, days=plan["days"],
                approved_slot_days=schedule_plan.approved_slot_days(plan, people),
                approved_fixed_days=fixed_days,
            )

        approve()
        self.registry.cancel_schedule_approval("sound", "2026-11")
        cancelled = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertIsNone(cancelled["approved"])
        self.assertEqual(cancelled["approved_fixed_days"], {})

        approve()
        imported = schedule_plan.excel_plan(
            self.registry, "sound", 2026, 11,
            [event(date(2026, 11, 8), ("звук", "Борис"))],
        )
        result = self.registry.import_excel_plan(
            1001, "sound", "2026-11",
            dates=imported["dates"], tasks=imported["tasks"],
            slots=imported["slots"], days=imported["days"],
            served_offsets=schedule_plan.served_offsets(imported, people),
            approved_slot_days=schedule_plan.approved_slot_days(imported, people),
        )
        self.assertEqual(result["approved_fixed_days"], {})
        self.assertEqual(result["approved"], imported["slots"])

    def _check_namesake_overview(self, *, one_off):
        from bot import schedule_editor

        reg = self.registry
        reg.sync_service_rosters({"sound": [
            RosterMember("Алексей", ("звук", "сборка")), RosterMember("Борис", ("звук",)),
            RosterMember("Дмитрий", ("сборка",)), RosterMember("Анна", ("сборка" if one_off else "звук",)),
        ]})
        reg.bind_service_member(1001, "sound", "Анна", 5005)
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        first, second, third = "2027-01-03", "2027-01-10", "2027-01-17"
        slots = {
            first: {"звук": ["Анна · 5005", "Анна · 5007"], "сборка": ["Дмитрий"]},
            second: {"звук": ["Анна · 5005", "Борис"], "сборка": ["Дмитрий"]},
            third: {"звук": ["Алексей", "Борис"], "сборка": ["Дмитрий"]},
        }
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=list(slots), tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots=slots, last_served={},
        )
        load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "approve", "version": load["version"], "acknowledged_warnings": load["warnings"],
        })
        self.assertEqual(bool(reg.get_schedule_plan("sound", "2027-01")["approved_one_off"]), one_off)
        reg.set_replacement("sound", second, "звук", "Анна", "Алексей", 501, "", "admin", 1001)
        # A non-member with the same name must not inherit the task contact.
        reg.set_replacement("sound", third, "звук", "Борис", "Анна", 5009, "", "admin", 1001)
        for departed in (False, True):
            if departed:
                reg.remove_service_member(1001, "sound", "Анна")
                reg.bind_service_member(1001, "sound", "Анна", 5007, tasks=["звук"])
            for summary in (False, True):
                with self.subTest(departed=departed, summary=summary):
                    text = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1), include_load=summary)
                    self.assertNotRegex(plain_text(text), r"500[579]|replacement:")
                    _, both, replaced, guest = text.split("👥 Нагрузка")[0].split("🗓 ")
                    self.assertEqual(plain_text(both).count("• Анна"), 2)
                    self.assertEqual(both.count("LINK:5005:"), 0 if departed else 1)
                    self.assertEqual(both.count("LINK:5007:"), 1)
                    self.assertNotIn("Анна", plain_text(replaced))
                    self.assertIn("LINK:501:", replaced)
                    self.assertIn("LINK:502:", replaced)
                    self.assertIn("• Анна", guest)
                    self.assertNotIn("LINK:5007:", guest)

    def test_month_overview_distinguishes_regular_namesakes(self):
        self._check_namesake_overview(one_off=False)

    def test_month_overview_distinguishes_one_off_and_regular_namesakes(self):
        self._check_namesake_overview(one_off=True)

    def _check_departed_one_off_namesakes(self, *, ranged):
        from bot import schedule_editor
        from bot.assignment_fields import resolve_assignment_fields

        reg = self.registry
        reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка"])
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "сборка", "Анна", 5007, "")
        first, second = "2027-01-03", "2027-01-10"
        former = ["Анна · 5005", "Анна · 5007"]
        slots = {first: {"звук": [*former, "Борис"]}, second: {"звук": former}}
        tasks = schedule_plan.plan_tasks(reg, "sound")
        if ranged:
            reg.set_service_task_enabled(1001, "sound", "сборка", False)
            tasks = [{"name": "звук", "needed": 1, "max": 3, "window": [0, 1], "default_day": 0}]
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=list(slots), tasks=tasks, slots=slots, last_served={},
        )

        def editor(action, state=None, **data):
            return schedule_editor.execute(reg, 1001, "sound", "2027-01", {
                "action": action, "version": state["version"] if state else None, **data,
            })

        load = editor("load")
        editor("approve", load, acknowledged_warnings=load["warnings"])
        reg.set_responsible_contact(1001, "sound", "сборка", "Новый", 5007)
        reg.bind_service_member(1001, "sound", "Анна", 5009, tasks=["звук"])
        reg.set_replacement("sound", first, "звук", "Борис", "Анна", 5009, "", "admin", 1001)
        plan = reg.get_schedule_plan("sound", "2027-01")
        people = self.people()
        keyed = schedule_plan.plan_events(plan, people, keyed=True)
        departed = [a.name for a in keyed[1].assignments]
        self.assertEqual(len(set(departed)), 2)
        self.assertNotIn("Анна", departed)
        self.assertEqual([a.name for a in schedule_plan.plan_events(plan, people)[1].assignments],
                         ["Анна", "Анна"])

        overview = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1), include_load=True)
        self.assertEqual(overview.count("LINK:5009:"), 1)
        self.assertEqual(overview.count("2 — Анна"), 2)
        self.assertEqual(plain_text(overview).split("👥")[0].count("Анна"), 5)
        preview = schedule_plan.approved_publication_preview(reg, self.service(), plan)
        self.assertEqual(preview.count("Анна"), 4)
        self.assertNotIn("LINK:5009:", preview)
        visible = [overview, preview]
        assignments = schedule_plan._max_schedule_assignments(reg, plan, people)
        for day, count in ((first, 3), (second, 2)):
            self.assertEqual(assignments[day]["звук"], ["Анна"] * count)
            moment = date.fromisoformat(day)
            fields = resolve_assignment_fields(
                reg, "sound", moment, "{week_task_assignments} {service_assignments[sound]}", moment,
            )
            for week in (fields.week, fields.dated_week, fields.services["sound"], fields.dated_services["sound"]):
                self.assertEqual(plain_text(week).count("Анна"), count)
                visible.append(week)
            self.assertEqual(fields.week.count("LINK:5009:"), int(day == first))
            self.assertNotIn("LINK:", fields.services["sound"])

        web = editor("load")
        self.assertEqual(web["errors"], [])
        self.assertEqual(web["approved"][first]["звук"], [*departed, "Анна"])
        self.assertEqual(web["approved"][second]["звук"], departed)
        cards = {card["key"]: card for card in web["people"]}
        for key in departed:
            self.assertFalse(cards[key]["in_roster"])
            self.assertEqual(cards[key]["name"], "Анна")
        draft = editor("create", web)
        self.assertTrue(any("нет в составе" in error for error in draft["errors"]))
        self.assertFalse(any("дважды" in error for error in draft["errors"]))
        self.assertEqual(draft["transfers"], [])
        plan = reg.get_schedule_plan("sound", "2027-01")
        copied = schedule_plan._max_schedule_assignments(reg, plan, people, draft=True)
        self.assertEqual(assignments, copied)
        self.assertEqual(schedule_plan.plan_changes(assignments, copied, {}), [])
        visible.extend(draft["errors"])
        visible.extend(draft["warnings"])
        visible.append(schedule_plan.plan_text("Звук", plan, schedule_plan.plan_summary(reg, plan, None), TZ))
        visible.append(schedule_plan.excel_text(reg, self.service(), plan, people))
        for working in (True, False):
            with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
                schedule_plan.plan_png(reg, plan, working=working)
            blocks = render.call_args.args[2]
            self.assertEqual([str(rows).count("Анна") for _, rows in blocks], [3, 2])
            visible.append(str(blocks))
        for text in visible:
            self.assertNotRegex(text, "5005|5007|former:|нет актуальной привязки")
        changed = editor("save", draft, operations=[{
            "op": "remove", "day": first, "task": "звук", "person": departed[0],
        }])
        self.assertEqual(changed["slots"][first]["звук"], [departed[1], "Анна"])
        self.assertEqual(changed["approved"][first]["звук"], [*departed, "Анна"])
        revised = schedule_plan._max_schedule_assignments(
            reg, reg.get_schedule_plan("sound", "2027-01"), people, draft=True,
        )
        self.assertEqual(len(schedule_plan.plan_changes(assignments, revised, {})), 1)
        self.assertIn("удалён — Анна", schedule_plan.plan_changes(assignments, revised, {})[0])
        self.assertTrue(changed["transfers"])
        for transfer in changed["transfers"]:
            self.assertNotRegex(transfer["error"], "5005|5007|former:|нет актуальной привязки")

    def test_departed_one_off_namesakes_and_incoming_substitute_keep_separate_assignments(self):
        self._check_departed_one_off_namesakes(ranged=False)

    def test_departed_one_off_namesakes_and_incoming_substitute_keep_separate_ranges(self):
        self._check_departed_one_off_namesakes(ranged=True)

    def _check_saved_assignment_owner(self, kind):
        from bot import schedule_editor
        from bot.assignment_fields import resolve_assignment_fields
        from bot.services import task_day_key

        reg = self.registry
        day, task, duty = "2027-01-03", "звук", "Дежурный"
        other = duty if kind == "required" else "сборка"
        assigned = {task: ["Анна", "Борис", "Алексей"]}
        if kind == "one_off":
            reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка"])
        elif kind == "mixed":
            reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=[task])
            assigned[other] = ["Анна"]
        else:
            reg.add_service_task(1001, "sound", duty)
            anchors = [task, "сборка"] if kind == "overlap" else ["сборка"]
            reg.set_task_dependency(1001, "sound", duty, anchors, mode="required")
            reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=[task, other])
            reg.bind_service_member(1001, "sound", "Алексей", 501, tasks=[task, duty])
            assigned.update({"сборка": ["Глеб"], duty: ["Алексей"], other: ["Анна"]})
        tasks = reg.plan_tasks("sound")
        if kind != "overlap":
            next(role for role in tasks if role["name"] == task).update(window=[0, 1], default_day=0)
        days = {day: {task_day_key("Анна", other): 0}} if kind != "one_off" else {}
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day], tasks=tasks,
            slots={day: assigned}, days=days, last_served={},
        )

        def load():
            return schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})

        draft = load()
        schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        plan = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(bool(plan["approved_one_off"]), kind in {"one_off", "mixed"})
        if kind in {"overlap", "required"}:
            self.assertEqual([item["kind"] for item in plan["approved_exceptions"]], [kind])
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", task, "Анна", 5007, "")
        self.assertEqual(load()["approved"][day][task][0], "Анна · 5005")
        if kind == "mixed":
            # An older post stored only the one-off, not the regular assignment.
            legacy = {"slots": plan["approved"], "approved_one_off": plan["approved_one_off"]}
            repost = {**plan, "telegram_approved_at": plan["approved_at"], "baseline": {"last_telegram": legacy}}
            snapshot = schedule_plan.telegram_schedule_snapshot(repost, self.people())
            self.assertCountEqual(
                [(item["task"], item["telegram_id"]) for item in snapshot["approved_one_off"]],
                [(task, 5005), (other, 5005)],
            )
        # A guest prevents direct transfer and forces the editor to replay
        # replacements for the whole task, including unchanged assignments.
        self.assertTrue(reg.set_replacement("sound", day, task, "Борис", "Гость", 6001, "", "admin", 1001))
        moment = date.fromisoformat(day)
        for departed in (False, True):
            if departed:
                roles = [task, other] if kind != "one_off" else [task]
                reg.bind_service_member(1001, "sound", "Анна", 5007, tasks=roles)
            with self.subTest(departed=departed):
                web = load()
                self.assertTrue(any("Гость" in error for error in web["errors"]))
                key, guest, colleague = web["approved"][day][task]
                self.assertEqual((guest, colleague), ("Гость", "Алексей"))
                if departed:
                    self.assertNotEqual(key, "Анна")
                    card = next(person for person in web["people"] if person["key"] == key)
                    self.assertEqual((card["name"], card["in_roster"]), ("Анна", False))
                else:
                    self.assertEqual(key, "Анна · 5005")
                if kind != "one_off":
                    self.assertEqual(web["approved"][day][other], [key])
                    self.assertEqual(web["approved_days"][day][other], "03.01")
                self.assertEqual(web["approved_days"][day][task], "03.01" if kind == "overlap" else "03.01–04.01")
                event, = schedule_plan.plan_events(plan, self.people(), keyed=True)
                self.assertEqual(next(item.name for item in event.assignments if item.task == task), key)
                preview = schedule_plan.approved_publication_preview(reg, self.service(), plan)
                overview = schedule_plan.month_overview(reg, 1001, "sound", moment)
                week = resolve_assignment_fields(reg, "sound", moment, "{week_task_assignments}", moment).week
                count = 1 if kind == "one_off" else 2
                for text in (preview, overview, week):
                    self.assertEqual(plain_text(text).count("Анна"), count)
                    self.assertEqual(text.count("LINK:5005:"), 0 if departed else count)
                    self.assertNotIn("LINK:5007:", text)
                    self.assertNotRegex(plain_text(text), "former:|5005|5007")
        current = reg.get_schedule_plan("sound", "2027-01")
        for field in ("approved", "approved_days", "approved_slot_days", "approved_fixed_days",
                      "approved_exceptions", "approved_one_off"):
            self.assertEqual(current[field], plan[field])

    def test_overlap_exception_keeps_both_assigned_roles_when_a_namesake_joins(self):
        self._check_saved_assignment_owner("overlap")

    def test_required_exception_keeps_owner_during_failed_transfer_and_window_replay(self):
        self._check_saved_assignment_owner("required")

    def test_one_off_keeps_owner_during_failed_transfer_and_window_replay(self):
        self._check_saved_assignment_owner("one_off")

    def test_one_off_keeps_regular_role_on_same_day_during_failed_transfer(self):
        self._check_saved_assignment_owner("mixed")

    def _check_replacement_chain_through_old_roster_key(self, *, ranged, fixed=False):
        from bot import schedule_editor
        from bot.assignment_fields import resolve_assignment_fields

        reg = self.registry
        reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["звук"])
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        day = "2027-01-03"
        slots = {day: {"звук": ["Анна · 5005", "Борис"]}}
        tasks = schedule_plan.plan_tasks(reg, "sound")
        if ranged:
            reg.set_service_task_enabled(1001, "sound", "сборка", False)
            tasks = [{"name": "звук", "needed": 1, "max": 2, "window": [0, 1], "default_day": 0}]
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day], tasks=tasks,
            slots=slots, last_served={},
        )
        plan = reg.approve_schedule_plan(
            1001, "sound", "2027-01", slots, chat_id=None, message_id=None,
            approved_fixed_days={day: {"звук": {"Анна · 5005": 0}}} if fixed else {},
        )
        reg.set_responsible_contact(1001, "sound", "звук", "Новый", 5007)
        reg.set_replacement("sound", day, "звук", "Борис", "Анна", 5005, "", "admin", 1001)
        moment = date.fromisoformat(day)
        for expected, account in (("Анна", 5005), ("Глеб", 503)):
            if expected == "Глеб":
                reg.set_replacement("sound", day, "звук", "Анна", "Глеб", 503, "", "admin", 1001)
            with self.subTest(expected=expected):
                people = self.people()
                _, assignments = schedule_plan.max_schedule_version(reg, plan, people)
                self.assertEqual(assignments[day]["звук"], [expected])
                body = (schedule_plan.max_approved_range_text(reg, plan, people) if ranged else
                        schedule_plan.max_assignment_body("sound", assignments, reg.service_display_names("sound")))
                self.assertEqual(plain_text(body).count(expected), 1)
                if expected == "Глеб":
                    self.assertNotIn("Анна", plain_text(body))
                overview = schedule_plan.month_overview(reg, 1001, "sound", moment)
                week = resolve_assignment_fields(reg, "sound", moment, "{week_task_assignments}", moment).week
                # The weekly reminder lists separate fixed and flexible roles.
                for text, count in ((overview, 1), (week, 2 if fixed else 1)):
                    self.assertEqual(text.count(f"LINK:{account}:"), count)
                    self.assertEqual(plain_text(text).count(expected), count)
                    self.assertNotRegex(plain_text(text), "5005|5007|с одинаковым именем")
                    if expected == "Глеб":
                        self.assertNotIn("Анна", plain_text(text))
                with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
                    schedule_plan.plan_png(reg, plan)
                rows = str(render.call_args.args[2])
                self.assertEqual(rows.count(expected), 1)
                if expected == "Глеб":
                    self.assertNotIn("Анна", rows)
                web = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
                self.assertEqual(web["approved"][day]["звук"], [expected])
                self.assertEqual(web["approved_days"][day]["звук"], "03.01–04.01" if ranged else "03.01")
                self.assertEqual(web["slots"], web["approved"])
                self.assertTrue(web["errors"])
                self.assertNotRegex(" ".join(web["errors"]), "5005|5007")
                with self.assertRaisesRegex(ValueError, "назначени"):
                    schedule_editor.execute(reg, 1001, "sound", "2027-01", {
                        "action": "create", "version": web["version"],
                    })
        current = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(current["approved"], slots)
        self.assertFalse(current["draft_changed"])

    def test_max_counts_a_replacement_into_an_old_key_of_the_same_account_once(self):
        self._check_replacement_chain_through_old_roster_key(ranged=False)

    def test_range_chain_replaces_both_keys_of_one_account_after_roster_change(self):
        self._check_replacement_chain_through_old_roster_key(ranged=True)

    def test_web_preserves_flexible_period_when_replacement_merges_with_a_fixed_assignment(self):
        self._check_replacement_chain_through_old_roster_key(ranged=True, fixed=True)

    def test_reminders_and_max_resolve_old_roster_key_after_computing_approved_date(self):
        reg = self.registry
        reg.sync_service_rosters({"sound": [RosterMember("Анна", ("звук",))]})
        reg.bind_service_member(1001, "sound", "Анна", 5005)
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        day, key = "2027-01-03", "Анна · 5005"
        slots = {day: {"звук": [key]}}
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots=slots, last_served={},
        )
        plan = reg.approve_schedule_plan(
            1001, "sound", "2027-01", slots, chat_id=None, message_id=None,
            approved_slot_days={day: {"звук": {key: -1}}},
        )
        reg.set_responsible_contact(1001, "sound", "звук", "Аня", 5007)
        people = self.people()
        for keyed, expected in ((True, key), (False, "Анна")):
            events = schedule_plan.plan_events(plan, people, keyed=keyed)
            self.assertEqual([(e.event_date, a.name) for e in events for a in e.assignments],
                             [(date(2027, 1, 2), expected)])
        self.assertEqual(schedule_plan._max_schedule_assignments(reg, plan, people)["2027-01-02"]["звук"],
                         ["Анна"])
        self.assertEqual(reg.get_schedule_plan("sound", "2027-01")["approved"], slots)

    def test_excel_overview_links_same_roster_member_as_publication_without_granting_a_task(self):
        reg = self.registry
        loaded = schedule_plan.excel_plan(
            reg, "sound", 2027, 1, [event(date(2027, 1, 3), ("сборка", "Борис"))],
        )
        plan = reg.import_excel_plan(
            1001, "sound", "2027-01", dates=loaded["dates"], tasks=loaded["tasks"],
            slots=loaded["slots"], days=loaded["days"],
        )
        contacts = reg.list_responsible_contacts(1001, "sound")
        self.assertNotIn(("сборка", "Борис"), {(row["task"], row["name"]) for row in contacts})
        overview = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1))
        preview = schedule_plan.approved_publication_preview(reg, self.service(), plan)
        for text in (overview, preview):
            self.assertEqual(text.count("LINK:502:"), 1)
            self.assertIn("Борис", plain_text(text))
        self.assertEqual(reg.list_responsible_contacts(1001, "sound"), contacts)
        self.assertEqual(next(p["tasks"] for p in self.people() if p["telegram_id"] == 502), ["звук"])

    def _check_external_replacement_chain(self, *, ranged):
        from bot import schedule_editor
        from bot.assignment_fields import AssignmentFieldResolutionError

        reg = self.registry
        reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка"])
        day = "2027-01-03"
        slots = {day: {"звук": ["Анна", "Борис"], "сборка": ["Дмитрий"]}}
        tasks = schedule_plan.plan_tasks(reg, "sound")
        if ranged:
            reg.set_service_task_enabled(1001, "sound", "сборка", False)
            slots[day].pop("сборка")
            tasks = [{"name": "звук", "needed": 1, "max": 2, "window": [0, 1], "default_day": 0}]
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day], tasks=tasks,
            slots=slots, last_served={},
        )
        load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "approve", "version": load["version"], "acknowledged_warnings": load["warnings"],
        })
        reg.remove_service_member(1001, "sound", "Анна")
        for old, new, account in (("Борис", "Анна", 5007), ("Анна", "Алексей", 501), ("Алексей", "Глеб", 503)):
            self.assertTrue(reg.set_replacement("sound", day, "звук", old, new, account, "", "admin", 1001))
        for active in ((), (5005,), (5005, 5007)):
            if active == (5005,):
                reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка"])
            elif active:
                with reg._connection() as db:
                    reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
            with self.subTest(active=active):
                plan = reg.get_schedule_plan("sound", "2027-01")
                preview = schedule_plan.approved_publication_preview(reg, self.service(), plan)
                overview = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1), include_load=True)
                self.assertEqual(overview.count("с одинаковым именем"), 1)
                self.assertEqual(plain_text(overview).count("• Анна"), 2)
                self.assertEqual(overview.count("LINK:5005:"), preview.count("LINK:5005:"))
                for account in (5005, 5007, 501, 502, 503):
                    self.assertEqual(overview.count(f"LINK:{account}:"), int(account in active))
                self.assertNotRegex(plain_text(overview), r"500[57]|guest:|replacement:")
                self.assertEqual(overview.count("1 — Анна"), 2)
                with self.assertRaises(AssignmentFieldResolutionError):
                    schedule_plan.max_schedule_version(reg, plan, self.people())

    def test_month_overview_checks_namesakes_after_each_external_replacement(self):
        self._check_external_replacement_chain(ranged=False)

    def test_range_overview_checks_namesakes_after_each_external_replacement(self):
        self._check_external_replacement_chain(ranged=True)

    def test_month_overview_replacement_into_same_account_keeps_chain_unambiguous(self):
        reg = self.registry
        day = "2027-01-03"
        slots = {day: {"звук": ["Алексей", "Борис"], "сборка": ["Дмитрий"]}}
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots=slots, last_served={},
        )
        reg.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        reg.set_replacement("sound", day, "звук", "Борис", "Алексей", 501, "", "admin", 1001)
        reg.set_replacement("sound", day, "звук", "Алексей", "Глеб", 503, "", "admin", 1001)
        overview = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1))
        self.assertNotIn("с одинаковым именем", overview)
        self.assertNotIn("LINK:501:", overview)
        self.assertEqual(overview.count("LINK:503:"), 1)

    def test_one_off_assignee_overrides_namesake_only_on_the_approved_date(self):
        from bot import schedule_editor
        from bot.admin_report import report_text
        from bot.personal_reminders import personal_reminder_forecast

        registry = self.registry
        registry.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка"])
        registry.set_service_member_tasks(1001, "sound", "Анна", [])
        with registry._connection() as db:
            registry._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        registry.set_user_notifications_enabled(5007, "sound", True)
        registry.add_schedule(registry.ensure_user_text(5007, "sound", "звук"), 1, "18:00")
        first, second = "2027-01-03", "2027-01-10"
        slots = {
            first: {"звук": ["Алексей"], "сборка": ["Дмитрий"]},
            second: {"звук": ["Анна · 5007"], "сборка": ["Дмитрий"]},
        }
        registry.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=list(slots),
            tasks=schedule_plan.plan_tasks(registry, "sound"), slots=slots, last_served={},
        )
        current = schedule_editor.execute(registry, 1001, "sound", "2027-01", {"action": "load"})
        current = schedule_editor.execute(registry, 1001, "sound", "2027-01", {
            "action": "save", "version": current["version"],
            "operations": [{"op": "replace", "day": first, "task": "звук",
                            "person": "Алексей", "new_person": "Анна · 5005"}],
        })
        month = date(2027, 1, 1)
        draft = schedule_plan.month_overview(registry, 1001, "sound", month, include_load=True)
        self.assertIn("Не утверждён", draft)
        self.assertNotIn(" · 5005", plain_text(draft))
        self.assertIn("LINK:5005:", draft)
        self.assertLess(draft.index("LINK:5005:"), draft.index("LINK:5007:"))
        schedule_editor.execute(registry, 1001, "sound", "2027-01", {
            "action": "approve", "version": current["version"], "acknowledged_warnings": current["warnings"],
        })
        with self.assertRaises(PermissionError):
            registry.set_confirmation("sound", first, "звук", 5007, "confirmed")
        # A reply saved before the reassignment can still exist in a legacy DB.
        with registry._connection() as db:
            registry._save_confirmation(db, "sound", first, "звук", 5007, "Анна", "confirmed")
        overview = schedule_plan.month_overview(registry, 1001, "sound", month, include_load=True)
        for text in (draft, overview):
            self.assertEqual(text.count("1 — Анна · интервалы"), 2)
            self.assertNotIn("Анна · 5005", text)
        self.assertEqual(overview.count("LINK:5005:"), 1)
        self.assertEqual(overview.count("LINK:5007:"), 1)
        self.assertLess(overview.index("LINK:5005:"), overview.index("LINK:5007:"))
        report = report_text(
            registry, self.service(), date.fromisoformat(first),
            {"звук": {"names": ["Анна"]}}, 1001, 4096,
        )
        self.assertIn("LINK:5005:", report)
        self.assertNotIn("LINK:5007:", report)
        self.assertIn("нет ответа", report)
        forecast = personal_reminder_forecast(
            registry, 1001, "sound", month, datetime(2027, 1, 1, tzinfo=TZ),
        )
        sound = [entry for entry in forecast if "· звук · Анна" in entry]
        self.assertEqual(len(sound), 2)
        self.assertIn("уведомления выключены", sound[0])
        self.assertIn("запланировано", sound[1])

    def _approve_one_off_range(self, *, namesake=False):
        from bot import schedule_editor

        reg = self.registry
        reg.set_service_task_enabled(1001, "sound", "сборка", False)
        reg.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        reg.bind_service_member(1001, "sound", "Анна", 5005)
        reg.set_service_member_day(1001, "sound", "Анна", -2)
        if namesake:
            with reg._connection() as db:
                reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        key = "Анна · 5005" if namesake else "Анна"
        day = "2027-01-10"
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day],
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-3, 1], "default_day": -3}],
            slots={day: {"звук": [key]}}, last_served={},
        )
        current = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "approve", "version": current["version"], "acknowledged_warnings": current["warnings"],
        })
        plan = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(plan["approved_fixed_days"][day]["звук"][key], -2)
        previous = {"slots": {day: {"звук": ["Борис"]}}, "days": {}}
        return {**plan, "message_ids": [42], "chat_id": self.service()["group_chat_id"],
                "baseline": {**previous, "last_telegram": previous}}

    def test_one_off_replacement_uses_saved_name_after_namesake_leaves(self):
        from bot import schedule_editor

        reg = self.registry
        self._approve_one_off_range(namesake=True)
        reg.set_responsible_contact(1001, "sound", "звук", "Анна", 5005)
        reg.set_replacement("sound", "2027-01-08", "звук", "Анна", "Борис", 502, "", "admin", 1001)
        plan = reg.get_schedule_plan("sound", "2027-01")
        option, = schedule_plan.draft_replacement_options(reg, plan)
        self.assertEqual(option["error"], "")
        self.assertEqual(option["proposed"], ["Борис"])
        self.assertEqual(option["proposed_dates"], {"Борис": "2027-01-08"})
        load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        self.assertEqual(load["errors"], [])
        draft = schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "create", "version": load["version"],
        })
        self.assertEqual(draft["slots"]["2027-01-10"]["звук"], ["Борис"])
        self.assertEqual(draft["days"], load["days"])

    def test_one_off_replacement_rejects_two_assignees_with_same_name_and_date(self):
        from bot import schedule_editor

        reg = self.registry
        reg.bind_service_member(1001, "sound", "Анна", 5005, tasks=["сборка"])
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        day = "2027-01-10"
        slots = {day: {"звук": ["Анна · 5005", "Анна · 5007"], "сборка": ["Дмитрий"]}}
        reg.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=[day], tasks=schedule_plan.plan_tasks(reg, "sound"),
            slots=slots, last_served={},
        )
        load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "approve", "version": load["version"], "acknowledged_warnings": load["warnings"],
        })
        reg.set_replacement("sound", day, "звук", "Анна", "Борис", 502, "", "admin", 1001)
        plan = reg.get_schedule_plan("sound", "2027-01")
        option, = schedule_plan.draft_replacement_options(reg, plan)
        self.assertIn("с одинаковым именем", option["error"])
        self.assertEqual(option["proposed"], slots[day]["звук"])
        load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        self.assertIn(option["error"], load["errors"])
        self.assertEqual(load["slots"], slots)
        overview = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1), include_load=True)
        self.assertIn(option["error"], overview)
        self.assertIn("LINK:5005:", overview)
        self.assertIn("LINK:5007:", overview)
        self.assertNotIn("LINK:502:", overview)
        self.assertIn("0 — Борис", overview)
        with self.assertRaisesRegex(ValueError, "с одинаковым именем"):
            schedule_editor.execute(reg, 1001, "sound", "2027-01", {
                "action": "create", "version": load["version"],
            })
        self.assertEqual(reg.get_schedule_plan("sound", "2027-01")["approved"], slots)

    def test_one_off_publications_follow_original_account_when_roster_keys_change(self):
        plan = self._approve_one_off_range()
        with self.registry._connection() as db:
            self.registry._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        for removed in (False, True):
            with self.subTest(removed=removed):
                if removed:
                    self.registry.remove_service_member(1001, "sound", "Анна")
                    self.registry.bind_service_member(1001, "sound", "Анна", 5007, tasks=["звук"])
                overview = schedule_plan.month_overview(self.registry, 1001, "sound", date(2027, 1, 1))
                self.assertEqual(plain_text(overview).count("Анна"), 1)
                self.assertIn("08.01 (пт)", overview)
                for text in (overview,
                             schedule_plan.approved_publication_preview(self.registry, self.service(), plan),
                             schedule_plan.approved_update_notice(self.registry, self.service(), plan)):
                    self.assertIn("Анна", plain_text(text))
                    self.assertEqual("LINK:5005:" in text, not removed)
                    self.assertNotIn("LINK:5007:", text)

    def test_rebased_one_off_key_keeps_identity_and_dates_in_publication_comparison(self):
        from bot import schedule_editor

        reg = self.registry
        self._approve_one_off_range()
        original = reg.get_schedule_plan("sound", "2027-01")
        asyncio.run(schedule_plan.publish(
            self.bot, reg, self.service(), original, 1001, LOG, 4096, approved_only=True,
        ))
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
        draft = schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "create", "version": load["version"],
        })
        schedule_editor.execute(reg, 1001, "sound", "2027-01", {
            "action": "approve", "version": draft["version"], "acknowledged_warnings": draft["warnings"],
        })
        current = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(current["approved"]["2027-01-10"]["звук"], ["Анна · 5005"])
        self.assertIsNone(schedule_plan.approved_update_notice(reg, self.service(), current))
        preview = schedule_plan.approved_publication_preview(reg, self.service(), current)
        self.assertEqual(plain_text(preview).count("Анна"), 1)

    def test_new_namesake_after_qualification_preserves_approved_key_and_real_day_changes(self):
        reg = self.registry
        self._approve_one_off_range()
        original = reg.get_schedule_plan("sound", "2027-01")
        asyncio.run(schedule_plan.publish(
            self.bot, reg, self.service(), original, 1001, LOG, 4096, approved_only=True,
        ))
        reg.set_service_member_tasks(1001, "sound", "Анна", ["звук"])

        def approve(day):
            draft = reg.set_schedule_day(1001, "sound", "2027-01", "2027-01-10", "Анна", day, task="звук")
            return reg.approve_schedule_without_publication(
                1001, "sound", "2027-01", expected_version=reg.schedule_plan_version(draft),
            )

        unchanged = approve(None)
        asyncio.run(schedule_plan.publish(
            self.bot, reg, self.service(), unchanged, 1001, LOG, 4096, approved_only=True,
        ))
        moved = approve(-1)
        self.assertEqual(unchanged["approved_one_off"], [])
        self.assertEqual(unchanged["approved"], original["approved"])
        self.assertEqual(unchanged["approved_slot_days"], original["approved_slot_days"])
        with reg._connection() as db:
            reg._write_contact(db, 1001, "sound", "звук", "Анна", 5007, "")
        self.assertIsNone(schedule_plan.approved_update_notice(reg, self.service(), unchanged))
        preview = schedule_plan.approved_publication_preview(reg, self.service(), unchanged)
        self.assertEqual(plain_text(preview).count("Анна"), 1)
        self.assertIn("LINK:5005:", preview)
        self.assertNotIn("LINK:5007:", preview)
        # A removal earlier in the month must not rekey the retained assignment.
        prior = unchanged["baseline"]["last_telegram"]
        earlier = {**prior["approved_one_off"][0], "sunday": "2027-01-03", "date": "2027-01-01"}
        history = {**prior, "slots": {"2027-01-03": {"звук": ["Анна"]}, **prior["slots"]},
                   "approved_one_off": [earlier, *prior["approved_one_off"]]}
        removed = {**unchanged, "baseline": {**unchanged["baseline"], "last_telegram": history}}
        removal = schedule_plan.approved_update_notice(reg, self.service(), removed)
        self.assertIn("03.01", removal)
        self.assertNotIn("10.01", removal)
        self.assertEqual(removal.count("LINK:5005:"), 1)
        notice = schedule_plan.approved_update_notice(reg, self.service(), moved)
        self.assertIn("сб 09.01", notice)
        self.assertEqual(notice.count("LINK:5005:"), 1)
        self.assertNotIn("LINK:5007:", notice)
        self.assertNotIn(" → ", notice)
        asyncio.run(schedule_plan.publish(
            self.bot, reg, self.service(), moved, 1001, LOG, 4096, approved_only=True,
        ))
        published = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(published["approved_one_off"], [])
        saved, = published["baseline"]["last_telegram"]["approved_one_off"]
        self.assertEqual((saved["telegram_id"], saved["date"]), (5005, "2027-01-09"))
        # A roster change alone must not reassign the published approval.
        reg.remove_service_member(1001, "sound", "Анна")
        reg.bind_service_member(1001, "sound", "Анна", 5007, tasks=["звук"])
        preview = schedule_plan.approved_publication_preview(reg, self.service(), published)
        self.assertNotIn("LINK:5007:", preview)
        overview = schedule_plan.month_overview(reg, 1001, "sound", date(2027, 1, 1), include_load=True)
        self.assertNotIn("LINK:5007:", overview)
        self.assertIn("0 — Анна", overview)
        self.assertIsNone(schedule_plan.approved_update_notice(reg, self.service(), published))
        asyncio.run(schedule_plan.publish(
            self.bot, reg, self.service(), published, 1001, LOG, 4096,
            approved_only=True, expected_text=preview,
        ))
        repeated = reg.get_schedule_plan("sound", "2027-01")
        self.assertEqual(repeated["baseline"]["last_telegram"]["approved_one_off"], [saved])

    def test_removed_one_off_does_not_mention_a_namesake_who_reuses_the_key(self):
        from bot import schedule_editor

        reg = self.registry
        first, second = "2027-01-03", "2027-01-10"

        def approve(day, account, *, qualified):
            reg.bind_service_member(1001, "sound", "Анна", account, tasks=["звук"] if qualified else [])
            slots = {key: {"звук": ["Анна"] if key == day else [], "сборка": ["Дмитрий"]}
                     for key in (first, second)}
            reg.save_schedule_draft(
                "sound", "2027-01", run_id=None, dates=list(slots), tasks=schedule_plan.plan_tasks(reg, "sound"),
                slots=slots, last_served={},
            )
            load = schedule_editor.execute(reg, 1001, "sound", "2027-01", {"action": "load"})
            schedule_editor.execute(reg, 1001, "sound", "2027-01", {
                "action": "approve", "version": load["version"], "acknowledged_warnings": load["warnings"],
            })
            return reg.get_schedule_plan("sound", "2027-01")

        original = approve(first, 5005, qualified=False)
        asyncio.run(schedule_plan.publish(
            self.bot, reg, self.service(), original, 1001, LOG, 4096, approved_only=True,
        ))
        reg.remove_service_member(1001, "sound", "Анна")
        for day, qualified in ((second, False), (first, True), (second, True)):
            with self.subTest(day=day, qualified=qualified):
                current = approve(day, 5007, qualified=qualified)
                previous = current["baseline"]["last_telegram"]
                self.assertEqual(previous["approved_one_off"][0]["telegram_id"], 5005)
                notice = schedule_plan.approved_update_notice(reg, self.service(), current)
                self.assertIsNotNone(notice)
                lines = [line for line in notice.splitlines() if line.startswith("•")]
                if day == first:
                    self.assertEqual(len(lines), 1)
                    removal, addition = lines[0].split(" → ")
                else:
                    removal, addition = lines
                    self.assertIn("10.01", addition)
                self.assertIn("03.01", removal)
                self.assertIn("Анна", removal)
                self.assertNotIn("LINK:", removal)
                self.assertIn("LINK:5007:", addition)
                preview = schedule_plan.approved_publication_preview(reg, self.service(), current)
                self.assertEqual(preview.count("LINK:5007:"), 1)
                self.assertNotIn("\x00previous:", preview + notice)
                self.assertEqual(current, reg.get_schedule_plan("sound", "2027-01"))

    def test_one_off_fixed_day_and_notice_keep_name_when_disambiguated_key_expires(self):
        from bot.assignment_fields import resolve_assignment_fields

        plan = self._approve_one_off_range(namesake=True)
        self.registry.remove_service_member(1001, "sound", "Анна")
        self.registry.bind_service_member(1001, "sound", "Анна", 5007, tasks=["звук"])
        sunday = date(2027, 1, 10)
        snapshot = schedule_plan.approved_range_week(self.registry, "sound", sunday)
        self.assertEqual(schedule_plan.range_assignment_roles(self.registry, "sound", sunday, snapshot),
                         {(date(2027, 1, 8), "Анна"): (True,)})
        previous = schedule_plan.telegram_schedule_snapshot(plan)
        changed = {**plan, "approved": {sunday.isoformat(): {"звук": ["Алексей"]}},
                   "approved_one_off": [], "baseline": {**previous, "last_telegram": previous}}
        for text in (schedule_plan.approved_publication_preview(self.registry, self.service(), plan),
                     schedule_plan.approved_update_notice(self.registry, self.service(), plan),
                     schedule_plan.approved_update_notice(self.registry, self.service(), changed)):
            self.assertIn("Анна", plain_text(text))
            self.assertNotIn(" · 5005", text)
            self.assertNotIn("LINK:5007:", text)
        friday = date(2027, 1, 8)
        self.registry.set_replacement(
            "sound", friday.isoformat(), "звук", "Анна", "Борис", 502, "", "admin", 1001,
        )
        fields = resolve_assignment_fields(
            self.registry, "sound", friday, "{week_task_assignments}", friday, source_sunday=sunday.isoformat(),
        )
        self.assertEqual(fields.coverage, {("sound", "звук", "Борис", friday, friday)})
        self.assertIn("LINK:502:", fields.week)

    def test_month_overview_uses_published_range_and_fixed_day(self):
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        self.registry.set_service_member_day(1001, "sound", "Алексей", -5)
        run = schedule_plan.free_run("sound", 2026, 11)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, run, None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Алексей"]
        slots["2026-11-08"]["звук"] = ["Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None, days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        text = schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 11, 1),
        )
        self.assertIn("🗓 27.10 (вт)", text)
        self.assertIn("🗓 05.11 (чт) – 09.11 (пн)", text)
        self.assertNotIn("🎚️ звук", text)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, "sound", date(2026, 11, 1))
        _, columns, blocks = render.call_args.args
        self.assertEqual(columns, [("ЗВУК", 1)])
        self.assertEqual(blocks[:2], [
            (["27.10 (вт)"], [["Алексей"]]),
            (["05.11 (чт) – 09.11 (пн)"], [["Борис"]]),
        ])

    def test_neighbor_month_overview_keeps_replaced_fixed_and_range_assignments(self):
        from bot.ui import plain_text

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        self.registry.set_service_member_day(1001, "sound", "Алексей", -3)
        self.registry.set_responsible_contact(
            1001, "sound", "звук", "Виктор", 504,
        )
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Алексей", "Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "Алексей", "Виктор",
            504, "", "admin", 1001,
        )

        text = plain_text(schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 10, 1),
        ))

        self.assertIn("29.10 (чт)", text)
        self.assertIn("29.10 (чт) – 02.11 (пн)", text)
        self.assertEqual(text.count("Виктор"), 1)
        self.assertEqual(text.count("Борис"), 1)

    def test_month_overview_dedupes_replacement_into_already_assigned_person(self):
        from bot.ui import plain_text

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Алексей", "Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "Алексей", "Борис",
            502, "", "admin", 1001,
        )

        text = plain_text(schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 10, 1),
        ))

        self.assertEqual(text.count("Борис"), 1)

    def test_month_overview_includes_fixed_date_outside_task_window(self):
        from bot.ui import plain_text

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=0)
        self.registry.set_service_member_day(1001, "sound", "Алексей", 2)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-29"]["звук"] = ["Алексей"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None, days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )

        text = plain_text(schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 12, 1),
        ))

        self.assertIn("01.12 (вт)", text)

    def test_range_overview_includes_unowned_active_replacement_once(self):
        from bot.ui import plain_text

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        self.registry.set_responsible_contact(1001, "sound", "звук", "Виктор", 504)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_replacement(
            "sound", "2026-10-29", "звук", "Алексей", "Виктор",
            504, "", "admin", 1001,
        )
        text = plain_text(schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 11, 1),
        ))
        self.assertEqual(text.count("Борис"), 1)
        self.assertEqual(text.count("Виктор"), 1)
        self.assertIn("LINK:504:", schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 11, 1),
        ))
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        text = plain_text(schedule_plan.month_overview(
            self.registry, 1001, "sound", date(2026, 11, 1),
        ))
        self.assertNotIn("Виктор", text)

    def test_range_overview_keeps_all_names_after_dedup_and_extra_replacement(self):
        from bot.ui import plain_text

        service = "sound"
        sunday = "2026-11-01"
        names = ["Альфа", "Бета", "Гамма"]
        for user_id, name in enumerate([*names, "Дельта"], start=601):
            self.registry.set_responsible_contact(1001, service, "звук", name, user_id)
        slots = {sunday: {"звук": names}}
        self.registry.save_schedule_draft(
            service, "2026-11", run_id=None, dates=[sunday],
            tasks=[{
                "name": "звук", "needed": 1, "max": 4,
                "window": [-3, 1], "default_day": -3,
            }],
            slots=slots, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, service, "2026-11", slots, chat_id=None, message_id=None,
            approved_fixed_days={sunday: {"звук": {"Альфа": -3}}},
        )
        for before, after, user_id in (("Альфа", "Бета", 602), ("Старый", "Дельта", 604)):
            self.registry.set_replacement(
                service, "2026-10-29", "звук", before, after, user_id, "", "admin", 1001,
            )
        text = plain_text(schedule_plan.month_overview(
            self.registry, 1001, service, date(2026, 11, 1),
        ))
        for name in ("Бета", "Гамма", "Дельта"):
            self.assertEqual(text.count(name), 1, text)
        with unittest.mock.patch("bot.schedule_png.render_month_png") as render:
            schedule_plan.month_png(self.registry, service, date(2026, 11, 1))
        _, _, blocks = render.call_args.args
        rows = [row[0] for _, assignments in blocks for row in assignments]
        expected = "Бета — 29.10 (чт) – 02.11 (пн)"
        self.assertIn(expected, text)
        self.assertIn(expected, rows)

    def test_range_excel_requires_real_dates_and_uses_approved_snapshot(self):
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        self.registry.set_service_member_day(1001, "sound", "Алексей", -5)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Алексей"]
        slots["2026-11-08"]["звук"] = ["Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        plan = self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        people = self.people()
        text = schedule_plan.excel_text(self.registry, self.service(), plan, people)
        self.assertIn("27.10 (вт)", text)
        self.assertIn("05.11 (чт) – 09.11 (пн)", text)
        self.assertIn("Файл Excel не создан", text)
        self.assertIn("это лист «ОКТЯБРЬ26»", text)
        with self.assertRaisesRegex(ValueError, "точные даты"):
            schedule_plan.excel_file(self.registry, self.service(), plan, people)

        self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-08", "Борис", -2,
        )
        working = self.registry.get_schedule_plan("sound", "2026-11")
        # Неутверждённая правка не превращает опубликованный диапазон в дату.
        self.assertTrue(schedule_plan.has_unresolved_range(working, people))
        plan = self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", working["slots"],
            chat_id=None, message_id=None, days=working["days"],
            approved_slot_days=schedule_plan.approved_slot_days(working, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(working, people),
        )
        self.assertFalse(schedule_plan.has_unresolved_range(plan, people))
        text = schedule_plan.excel_text(self.registry, self.service(), plan, people)
        self.assertIn("06.11 (пт)", text)
        self.assertNotIn("Файл Excel не создан", text)
        self.assertTrue(schedule_plan.excel_file(self.registry, self.service(), plan, people))

    def test_range_excel_outside_month_warning_skips_unresolved_default_day(self):
        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-1, day_to=1)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        plan = self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.assertTrue(schedule_plan.has_unresolved_range(plan, people))
        text = schedule_plan.excel_text(self.registry, self.service(), plan, people)
        self.assertIn("Файл Excel не создан", text)
        self.assertNotIn("это лист «ОКТЯБРЬ26»", text)

    def test_approved_range_week_keeps_offsets_and_replacements(self):
        from bot.app import _range_reminder_week

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        self.registry.set_service_member_day(1001, "sound", "Алексей", -5)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        slots = {day: {"звук": []} for day in plan["dates"]}
        slots["2026-11-01"]["звук"] = ["Алексей", "Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        people = self.people()
        self.assertIsNone(schedule_plan.approved_range_week(
            self.registry, "sound", date(2026, 11, 1),
        ))
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", slots, chat_id=None, message_id=None,
            days=plan["days"],
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            approved_fixed_days=schedule_plan.approved_fixed_days(plan, people),
        )
        self.registry.set_service_member_day(1001, "sound", "Алексей", -2)
        self.registry.set_replacement(
            "sound", "2026-10-27", "звук", "Алексей", "Борис",
            502, "", "admin", 1001,
        )
        window, task, assignments = schedule_plan.approved_range_week(
            self.registry, "sound", date(2026, 11, 1),
        )
        self.assertEqual(window, (-3, 1))
        self.assertEqual(task, "звук")
        self.assertEqual(assignments[date(2026, 10, 27)]["звук"], ["Борис"])
        self.assertEqual(assignments[date(2026, 10, 29)]["звук"], ["Борис"])
        self.assertNotIn(date(2026, 10, 30), assignments)
        resolved = _range_reminder_week(
            self.registry, "sound", {"task": None}, date(2026, 11, 1),
        )
        self.assertEqual(resolved[0], date(2026, 11, 1))
        self.assertEqual(resolved[1], (window, task, assignments))
        self.assertIsNone(_range_reminder_week(
            self.registry, "sound", {"task": "сборка"}, date(2026, 10, 29),
        ))
        self.assertIsNone(_range_reminder_week(
            self.registry, "sound", {"task": None}, date(2026, 10, 29),
        ))
        self.assertIsNone(schedule_plan.approved_range_week(
            self.registry, "sound", date(2026, 12, 6),
        ))

    def test_range_reminder_anchor_rejects_overlapping_week_starts(self):
        from bot.app import _range_reminder_week
        from bot.scheduler import group_reminder_occurrence
        from bot.service_registry import ReplacementResolutionError

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        later = {"2026-12-06": {"звук": ["Борис"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(later),
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-6, -5],
                    "default_day": -6}],
            slots=later, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-12", later, chat_id=None, message_id=None,
        )
        earlier = {"2026-11-29": {"звук": ["Алексей"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=list(earlier),
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [1, 2],
                    "default_day": 1}],
            slots=earlier, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", earlier, chat_id=None, message_id=None,
        )
        with self.assertRaisesRegex(ReplacementResolutionError, "двух недель"):
            _range_reminder_week(
                self.registry, "sound", {"task": "звук"}, date(2026, 11, 30),
            )
        with self.assertRaisesRegex(ValueError, "разных недель") as raised:
            group_reminder_occurrence(
                datetime(2026, 11, 29, 12, 0, tzinfo=TZ),
                {"task": "звук", "reminder_days": 0, "reminder_time": "18:00"},
                self.registry, "sound",
            )
        self.assertIn("29.11", str(raised.exception))
        self.assertIn("06.12", str(raised.exception))

    def test_range_reminder_anchor_filters_matches_by_period_before_raising(self):
        from bot.app import _range_reminder_week

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        later = {"2026-12-06": {"звук": ["Борис"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(later),
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [-6, -5],
                    "default_day": -6}],
            slots=later, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-12", later, chat_id=None, message_id=None,
        )
        earlier = {"2026-11-29": {"звук": ["Алексей"]}}
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=None, dates=list(earlier),
            tasks=[{"name": "звук", "needed": 1, "max": 1, "window": [1, 2],
                    "default_day": 1}],
            slots=earlier, last_served={},
        )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", earlier, chat_id=None, message_id=None,
        )
        reminder = {
            "task": "звук", "active_from": None, "active_until": "2026-11-29",
        }
        # December's week is outside the period; only November remains, so
        # delivery must not abort with a spurious ambiguity error.
        resolved = _range_reminder_week(
            self.registry, "sound", reminder, date(2026, 11, 30),
        )
        self.assertEqual(resolved[0], date(2026, 11, 29))

    def test_group_occurrence_uses_approved_range_not_current_settings(self):
        from bot.scheduler import group_reminder_occurrence

        self.registry.set_service_task_enabled(1001, "sound", "сборка", False)
        self.registry.set_readiness_settings(1001, "sound", day_from=-3, day_to=1)
        plan = asyncio.run(schedule_plan.build_draft(
            self.registry, schedule_plan.free_run("sound", 2026, 11), None, LOG,
        ))
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None,
        )
        self.registry.set_readiness_settings(1001, "sound", day_from=0, day_to=0)
        reminder = {
            "task": None, "reminder_days": 1, "reminder_time": "18:00",
            "active_from": "2026-11-01", "active_until": "2026-11-08",
        }
        self.assertEqual(
            group_reminder_occurrence(
                datetime(2026, 10, 28, 12, 0, tzinfo=TZ), reminder,
                self.registry, "sound",
            ),
            (date(2026, 11, 1), date(2026, 10, 31), date(2026, 11, 1)),
        )
        self.assertEqual(
            group_reminder_occurrence(
                datetime(2026, 10, 28, 19, 0, tzinfo=TZ), reminder,
                self.registry, "sound",
            ),
            (date(2026, 11, 1), date(2026, 10, 31), date(2026, 11, 1)),
        )
        self.assertIsNone(group_reminder_occurrence(
            datetime(2026, 11, 7, 19, 0, tzinfo=TZ), reminder,
            self.registry, "sound",
        ))

    def test_saved_fallback_day_matches_reminder_and_excel_dates(self):
        self.registry.set_readiness_settings(
            1001, "sound", day_from=-1, day_to=1
        )
        plan = self.draft()
        plan["slots"]["2026-11-01"] = {
            "звук": ["Алексей"], "сборка": [],
        }
        moment, key = schedule_plan.task_moments(
            plan, {}, "2026-11-01", "звук"
        )[0]
        self.assertEqual((moment, key), (date(2026, 10, 31), "Алексей"))

        approved = {
            **plan,
            "approved": plan["slots"],
            "approved_tasks": plan["tasks"],
            "approved_days": {},
        }
        events = schedule_plan.plan_events(approved, self.people())
        self.assertEqual(
            [
                (event.event_date, assignment.name)
                for event in events for assignment in event.assignments
                if event.event_date == date(2026, 10, 31)
            ],
            [(date(2026, 10, 31), "Алексей")],
        )
        self.assertIn(
            "⚠️ сб 31.10 звук — Алексей: это лист «ОКТЯБРЬ26»",
            schedule_plan.excel_text(
                self.registry, self.service(), plan, self.people()
            ),
        )

    @unittest.mock.patch(
        "bot.service_registry._current_month", return_value="2026-10"
    )
    def test_service_window_updates_working_fallback_but_not_approved_dates(
        self, _month,
    ):
        self.registry.set_readiness_settings(
            1001, "sound", day_from=-1, day_to=1
        )
        plan = self.draft()
        plan["tasks"] = [
            {**task, "window": [-1, 1]} for task in plan["tasks"]
        ]
        plan["slots"]["2026-11-08"] = {"звук": ["Алексей"], "сборка": []}
        self.registry.save_schedule_draft(
            "sound", "2026-11", run_id=plan["run_id"],
            dates=plan["dates"], tasks=plan["tasks"], slots=plan["slots"],
            last_served=plan["last_served"], note=plan.get("note"),
        )
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None, days=plan["days"],
            served_offsets=schedule_plan.served_offsets(plan, people),
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
        )
        for offset, end in ((0, 0), (-2, 1)):
            self.registry.set_readiness_settings(
                1001, "sound", day_from=offset, day_to=end
            )
            changed = self.registry.get_schedule_plan("sound", "2026-11")
            self.assertTrue(changed["dirty"])
            if offset == 0:
                self.assertTrue(all(
                    "default_day" not in task for task in changed["tasks"]
                ))
                self.assertTrue(all(
                    "window" not in task and "window_backup" in task
                    for task in changed["tasks"]
                ))
            else:
                self.assertTrue(all(
                    task.get("window") == [offset, end]
                    and "window_backup" not in task
                    for task in changed["tasks"]
                ))
            self.assertEqual(
                schedule_plan.task_moments(
                    changed, {}, "2026-11-08", "звук"
                )[0][0],
                date(2026, 11, 8) + timedelta(days=offset),
            )
            self.assertEqual(
                schedule_plan.task_moments(
                    changed, {}, "2026-11-08", "звук", approved=True
                )[0][0],
                date(2026, 11, 7),
            )
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", changed["slots"],
            chat_id=None, message_id=None, days=changed["days"],
            served_offsets=schedule_plan.served_offsets(changed, people),
            approved_slot_days=schedule_plan.approved_slot_days(changed, people),
        )
        published = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertEqual(
            schedule_plan.task_moments(
                published, {}, "2026-11-08", "звук", approved=True
            )[0][0],
            date(2026, 11, 6),
        )

    def test_approved_reminder_keeps_published_personal_day(self):
        self.registry.set_readiness_settings(
            1001, "sound", day_from=0, day_to=0
        )
        self.registry.set_service_member_day(
            1001, "sound", "Алексей", None
        )
        plan = self.draft()
        plan["slots"]["2026-11-01"] = {
            "звук": ["Алексей"], "сборка": [],
        }
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None,
            days=plan["days"],
            served_offsets=schedule_plan.served_offsets(plan, people),
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
        )

        self.registry.set_service_member_day(
            1001, "sound", "Алексей", -3
        )
        approved = self.registry.get_schedule_plan("sound", "2026-11")
        events = schedule_plan.plan_events(approved, self.people())
        assignments = [
            (event.event_date, assignment.name)
            for event in events for assignment in event.assignments
        ]
        self.assertIn((date(2026, 11, 1), "Алексей"), assignments)
        self.assertNotIn((date(2026, 10, 29), "Алексей"), assignments)

    def test_working_copy_excel_exports_use_edited_day_after_approval(self):
        day = "2026-11-08"
        plan = self.draft()
        slots = {
            moment: {task["name"]: [] for task in plan["tasks"]}
            for moment in plan["dates"]
        }
        slots[day]["звук"] = ["Алексей"]
        plan = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", slots
        )
        people = self.people()
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"],
            chat_id=None, message_id=None, days=plan["days"],
            served_offsets=schedule_plan.served_offsets(plan, people),
            approved_slot_days=schedule_plan.approved_slot_days(plan, people),
        )
        working = self.registry.set_schedule_day(
            1001, "sound", "2026-11", day, "Алексей", -2
        )

        self.assertTrue(working["dirty"])
        self.assertEqual(
            working["approved_slot_days"][day]["звук"]["Алексей"], 0
        )
        self.assertEqual(
            [
                (item.event_date, assignment.name)
                for item in schedule_plan.plan_events(working, people)
                for assignment in item.assignments
            ],
            [(date(2026, 11, 8), "Алексей")],
        )
        with self.subTest(output="text"):
            text = schedule_plan.excel_text(
                self.registry, self.service(), working, people
            )
            self.assertIn("Алексей (пт 06.11)", text)
        with self.subTest(output="xlsx"):
            workbook = load_workbook(BytesIO(schedule_plan.excel_file(
                self.registry, self.service(), working, people
            )))
            self.addCleanup(workbook.close)
            current_day = None
            assignments = []
            for row in workbook.active.iter_rows(values_only=True):
                if isinstance(row[0], datetime):
                    current_day = row[0].date()
                elif isinstance(row[0], date):
                    current_day = row[0]
                elif row[1] == "Алексей":
                    assignments.append((current_day, row[1]))
            self.assertEqual(assignments, [(date(2026, 11, 6), "Алексей")])

        approved = self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", working["slots"],
            chat_id=None, message_id=None, days=working["days"],
            served_offsets=schedule_plan.served_offsets(working, people),
            approved_slot_days=schedule_plan.approved_slot_days(working, people),
        )
        self.assertEqual(
            [
                (item.event_date, assignment.name)
                for item in schedule_plan.plan_events(approved, people)
                for assignment in item.assignments
            ],
            [(date(2026, 11, 6), "Алексей")],
        )

    def test_excel_import_replaces_approved_reminder_date_snapshot(self):
        self.registry.set_service_task_day(
            1001, "sound", "сборка", -4
        )
        people = self.people()
        old = self.draft()
        old["slots"]["2026-11-08"] = {
            "звук": [], "сборка": ["Дмитрий"],
        }
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", old["slots"],
            chat_id=None, message_id=None,
            days=old["days"],
            served_offsets=schedule_plan.served_offsets(old, people),
            approved_slot_days=schedule_plan.approved_slot_days(old, people),
        )
        imported = schedule_plan.excel_plan(
            self.registry, "sound", 2026, 11,
            [event(date(2026, 11, 8), ("сборка", "Дмитрий"))],
        )
        self.assertEqual(imported["days"]["2026-11-08"], {
            schedule_plan.task_day_key("Дмитрий", "сборка"): 0
        })
        self.registry.import_excel_plan(
            1001, "sound", "2026-11",
            dates=imported["dates"], tasks=imported["tasks"],
            slots=imported["slots"], days=imported["days"],
            served_offsets=schedule_plan.served_offsets(imported, people),
            approved_slot_days=schedule_plan.approved_slot_days(
                imported, people
            ),
        )
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        assignments = [
            (item.event_date, assignment.name)
            for item in schedule_plan.plan_events(plan, people)
            for assignment in item.assignments
            if assignment.task == "сборка"
        ]
        self.assertEqual(assignments, [(date(2026, 11, 8), "Дмитрий")])

    def test_excel_import_keeps_unknown_person_date_in_snapshots(self):
        self.registry.set_service_task_day(1001, "sound", "сборка", -4)
        loaded = schedule_plan.excel_plan(
            self.registry, "sound", 2026, 11,
            [event(date(2026, 11, 8), ("сборка", "Незнакомец"))],
        )
        people = self.people()
        approved_days = schedule_plan.approved_slot_days(loaded, people)
        offsets = schedule_plan.served_offsets(loaded, people)

        self.assertEqual(approved_days["2026-11-08"]["сборка"]["Незнакомец"], 0)
        self.assertEqual(offsets.get("2026-11-08", {}).get("Незнакомец", 0), 0)
        self.assertEqual(
            schedule_plan.served_days(loaded, people)["Незнакомец"],
            {date(2026, 11, 8)},
        )
        plan = self.registry.import_excel_plan(
            1001, "sound", "2026-11", dates=loaded["dates"],
            tasks=loaded["tasks"], slots=loaded["slots"], days=loaded["days"],
            served_offsets=offsets, approved_slot_days=approved_days,
        )
        self.assertEqual(
            [
                (item.event_date, assignment.name)
                for item in schedule_plan.plan_events(plan, people)
                for assignment in item.assignments
            ],
            [(date(2026, 11, 8), "Незнакомец")],
        )

    def test_sunday_only_kitchen_has_one_date_heading_in_draft_and_publication(self):
        day = "2026-12-06"
        plan = {
            "service_id": "kitchen", "month": "2026-12", "dates": [day], "approved": None,
            "tasks": [
                {"name": "старший", "needed": 1, "day": 0},
                {"name": "в смене", "needed": 1, "default_day": 0},
            ],
            "slots": {day: {"старший": ["Анна"], "в смене": ["Борис"]}},
            "days": {},
        }

        def texts():
            return [
                "\n".join(schedule_plan.plan_day_lines(plan, day, {}, {}, (0, 0), lambda *_: "")),
                schedule_plan.publication_text({"name": "Кухня"}, plan, []),
            ]

        for text in texts():
            self.assertEqual(text.count("06.12"), 1)
            self.assertIn("🗓 06.12", text)
            self.assertNotIn("Неделя", text)
            self.assertIn("Анна", text)
            self.assertIn("Борис", text)
        plan["days"][day] = {"Борис": 1}
        for text in texts():
            self.assertIn("🗓 Неделя 30.11–07.12", text)
            self.assertIn("пн 07.12", text)

    @unittest.mock.patch("bot.service_registry._current_month", return_value="2026-11")
    def test_task_day_shows_plan_by_weeks(self, _current_month):
        plan = self.draft()
        plan["slots"]["2026-11-01"] = {"звук": ["Алексей"], "сборка": ["Борис"]}
        plan = self.registry.set_schedule_slots(
            1001, "sound", "2026-11", plan["slots"]
        )
        plan = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertFalse(plan["dirty"])
        with self.assertRaises(ValueError):
            self.registry.set_service_task_day(1001, "sound", "сборка", 7)
        with self.assertRaises(ValueError):
            self.registry.set_service_task_day(1001, "sound", "нет такой", -4)
        self.registry.set_service_task_day(1001, "sound", "сборка", -4)
        task = next(
            item for item in self.registry.list_service_tasks("sound")
            if item["name"] == "сборка"
        )
        self.assertEqual(task["day_offset"], -4)
        # День задачи — в уже составленном графике, утверждённый — заново.
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertTrue(plan["dirty"])
        self.assertEqual(schedule_plan.task_days(plan), {"сборка": -4})
        self.assertEqual(
            next(t for t in self.draft()["tasks"] if t["name"] == "сборка")["day"],
            -4,
        )
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        assembly_person = plan["slots"]["2026-11-01"]["сборка"][0]
        sound_person = plan["slots"]["2026-11-01"]["звук"][0]
        summary = readiness.summarize(self.registry, self.run, with_plan=False)
        text = schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
        self.assertIn(
            "🗓 Неделя 26.10–01.11\n  ср 28.10\n    🧰 сборка\n"
            f"      • {assembly_person}°\n  вс 01.11\n    🎚️ звук\n"
            f"      • {sound_person}",
            text,
        )
        published = schedule_plan.publication_text(
            self.service(), plan, self.people()
        )
        self.assertIn(
            "\n\n🗓 Неделя 26.10–01.11\n  ср 28.10\n    🧰 сборка\n      • ",
            published,
        )
        self.assertIn("\n  вс 01.11\n    🎚️ звук\n      • ", published)
        self.assertIn("• Изменены дни служения", published)
        # Задача без людей во всех датах черновика — подсказка пересчитать.
        draft = {**plan, "approved": None, "slots": {
            day: {**tasks, "сборка": []} for day, tasks in plan["slots"].items()
        }}
        self.assertIn(
            "ℹ️ Никого во все даты: «сборка». Если задачу включили после "
            "составления — «🔄 Пересчитать».",
            schedule_plan.plan_text("ЗВУК", draft, summary, TZ),
        )
        self.assertNotIn(
            "Никого во все даты", schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
        )
        # Блок «Для Excel» — с фактическим днём задачи.
        self.assertIn(
            f"01.11: звук — {sound_person}; сборка (ср 28.10) — {assembly_person}",
            schedule_plan.excel_text(
                self.registry, self.service(), plan, self.people()
            ),
        )
        self.assertEqual(
            schedule_plan.slot_offset(
                plan, {"key": assembly_person}, "2026-11-01", "сборка"
            ),
            -4,
        )
        served = schedule_plan.served_days(plan, self.people())
        self.assertIn(
            date(2026, 10, 28), served[assembly_person]
        )
        self.assertIn(
            date(2026, 11, 1), served[sound_person]
        )
        # Разовый день человека главнее дня задачи — в скобках.
        plan = self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-01", assembly_person, -3
        )
        self.assertEqual(
            schedule_plan.slot_offset(plan, {"key": assembly_person}, "2026-11-01",
                                      "сборка"),
            -3,
        )
        self.assertIn(
            f"• {assembly_person}° (чт 29.10)",
            schedule_plan.plan_text("ЗВУК", plan, summary, TZ),
        )
        # С окном служения задачи без своего дня — под периодом окна.
        title, groups = schedule_plan.week_groups(plan, "2026-11-01", (-1, 1))
        self.assertEqual(title, "Неделя 26.10–02.11")
        self.assertEqual(
            [(label, offset) for label, offset, _ in groups],
            [("ср 28.10", -4), ("сб 31.10 – пн 02.11", None)],
        )
        # Только задачи со своим днём — окно служения не растягивает неделю.
        only_days = {**plan, "tasks": [
            task for task in plan["tasks"] if task["name"] == "сборка"
        ]}
        self.assertEqual(
            schedule_plan.week_groups(only_days, "2026-11-01", (-1, 1))[0],
            "Неделя 26.10–01.11",
        )
        # Задача, которой нет в графике, не трогает утверждённый график.
        plan = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertFalse(plan["dirty"])
        self.registry.set_service_task_day(1001, "sound", "спевка", -4)
        self.assertFalse(
            self.registry.get_schedule_plan("sound", "2026-11")["dirty"]
        )
        self.registry.set_service_task_day(1001, "sound", "сборка", None)
        plan = self.registry.get_schedule_plan("sound", "2026-11")
        self.assertTrue(plan["dirty"])
        self.assertEqual(schedule_plan.task_days(plan), {})
        self.assertIn(
            "🗓 01.11", schedule_plan.publication_text(
                self.service(), plan, self.people()
            ),
        )

    def test_day_for_one_date(self):
        plan = self.draft()
        plan["slots"]["2026-11-15"]["звук"] = ["Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", plan["slots"])
        plan = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertFalse(plan["dirty"])
        plan = self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-15", "Борис", -2
        )
        self.assertTrue(plan["dirty"])
        summary = readiness.summarize(self.registry, self.run, with_plan=False)
        self.assertIn(
            "• Борис° (пт 13.11)",
            schedule_plan.plan_text("ЗВУК", plan, summary, TZ),
        )
        published = schedule_plan.publication_text(
            self.service(), plan, self.people()
        )
        self.assertIn("• 15.11 Борис: пт 13.11", published)
        plan = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertFalse(plan["dirty"])
        plan = self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-15", "Борис", None
        )
        self.assertEqual(plan["days"], {})
        self.assertTrue(plan["dirty"])
        # Пересчёт сбрасывает разовые дни, как и другие правки.
        self.registry.set_schedule_day(
            1001, "sound", "2026-11", "2026-11-15", "Борис", -2
        )
        self.assertEqual(self.draft()["days"], {})

    def test_task_day_reset_bypasses_legacy_day_without_changing_other_tasks(self):
        self.registry.set_service_member_day(1001, "sound", "Алексей", -3)
        self.registry.add_service_task(1001, "sound", "Новая задача")
        plan = self.draft()
        day = "2026-11-15"
        slots = plan["slots"]
        slots[day]["звук"] = ["Алексей"]
        slots[day]["сборка"] = ["Алексей"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        plan = self.registry.set_schedule_day(
            1001, "sound", "2026-11", day, "Алексей", -1,
        )
        person = next(p for p in self.people() if p["key"] == "Алексей")
        plan = self.registry.set_schedule_day(
            1001, "sound", "2026-11", day, "Алексей", -2, task="звук",
        )
        self.assertEqual(schedule_plan.slot_offset(plan, person, day, "звук"), -2)
        self.assertEqual(schedule_plan.slot_offset(plan, person, day, "сборка"), -1)
        plan = self.registry.set_schedule_day(
            1001, "sound", "2026-11", day, "Алексей", None, task="звук",
        )
        self.assertIsNone(plan["days"][day][schedule_plan.task_day_key("Алексей", "звук")])
        self.assertEqual(schedule_plan.slot_offset(plan, person, day, "звук"), -3)
        self.assertEqual(schedule_plan.slot_offset(plan, person, day, "сборка"), -1)
        text = schedule_plan.publication_text(self.service(), plan, self.people())
        self.assertIn("чт 12.11", text)
        self.assertIn("сб 14.11", text)
        self.assertIn(
            "обычно", "\n".join(schedule_plan.change_lines(
                plan, self.people(), plan["slots"], {day: {"Алексей": -1}},
            )).lower(),
        )
        snapshots = schedule_plan.approved_slot_days(plan, self.people())
        self.assertEqual(snapshots[day]["звук"]["Алексей"], -3)
        self.assertEqual(snapshots[day]["сборка"]["Алексей"], -1)
        approved = asyncio.run(schedule_plan.publish(
            self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
        ))
        self.assertEqual(
            approved["approved_days"][day][schedule_plan.task_day_key("Алексей", "звук")],
            None,
        )
        event_dates = {
            (event.event_date, assignment.task)
            for event in schedule_plan.plan_events(approved, self.people())
            for assignment in event.assignments if assignment.name == "Алексей"
        }
        self.assertIn((date(2026, 11, 12), "звук"), event_dates)
        self.assertIn((date(2026, 11, 14), "сборка"), event_dates)
        slots[day]["Новая задача"] = ["Алексей"]
        added = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertEqual(schedule_plan.slot_offset(added, person, day, "Новая задача"), -1)
        with self.assertRaisesRegex(ValueError, "не назначен"):
            self.registry.set_schedule_day(
                1001, "sound", "2026-11", day, "Борис", -2, task="сборка",
            )
        slots[day]["звук"] = []
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertNotIn(schedule_plan.task_day_key("Алексей", "звук"), plan["days"][day])
        self.assertEqual(plan["days"][day]["Алексей"], -1)

    def test_order_only_change_is_not_dirty(self):
        plan = self.draft()
        slots = plan["slots"]
        slots["2026-11-01"]["звук"] = ["Алексей", "Борис"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.registry.approve_schedule_plan(
            1001, "sound", "2026-11", plan["slots"], chat_id=None,
            message_id=None,
        )
        slots["2026-11-01"]["звук"] = ["Борис", "Алексей"]
        plan = self.registry.set_schedule_slots(1001, "sound", "2026-11", slots)
        self.assertFalse(plan["dirty"])

    def test_save_failure_after_publish_is_reported(self):
        plan = self.draft()
        with unittest.mock.patch.object(
            self.registry, "approve_schedule_plan",
            side_effect=RuntimeError("locked"),
        ):
            with self.assertRaises(schedule_plan.PublishedNotSaved):
                asyncio.run(schedule_plan.publish(
                    self.bot, self.registry, self.service(), plan, 1001, LOG,
                    4096,
                ))

    def test_publish_without_chat_is_refused(self):
        plan = self.draft()
        self.registry.set_group_chat(1001, "sound", -1005555, enabled=False)
        with self.assertRaises(ValueError):
            asyncio.run(schedule_plan.publish(
                self.bot, self.registry, self.service(), plan, 1001, LOG, 4096,
            ))
        self.assertIsNone(
            self.registry.get_schedule_plan("sound", "2026-11")["approved"]
        )

    def test_plan_text_candidates_and_notes(self):
        self.registry.set_readiness_settings(
            1001, "sound",
            allocation_priority=readiness.ALLOCATION_RESPONDENTS_FIRST,
        )
        plan = self.draft()
        summary = readiness.summarize(self.registry, self.run, with_plan=False)
        text = schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
        self.assertIn("📋 ЗВУК › График › Опрос › ноябрь 2026", text)
        self.assertIn("📝 Черновик", text)
        self.assertIn("Ответили 3 из 4", text)
        self.assertIn("🗓 01.11", text)
        self.assertIn("👥 Нагрузка (дней служения в месяце):", text)
        # Глеб отметил 01 и 08 — подряд не ставится, 01.11 у Дмитрия.
        self.assertIn("   3 — Дмитрий (без Telegram)", text)
        self.assertIn("  🎚️ звук\n    • Борис", text)
        self.assertIn("Дмитрий", text)

        day = "2026-11-08"
        plan["slots"][day] = {"звук": ["Алексей"], "сборка": []}
        alex_option = readiness.option_key(day, "звук")
        summary.answered["Алексей"] = [alex_option]
        summary.available["Алексей"] = [alex_option]
        text = schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
        sound_week = text.split("🗓 08.11", 1)[1].split("🗓 15.11", 1)[0]
        self.assertIn("🎚️ звук\n    • Алексей\n", sound_week)
        self.assertNotIn(
            "⚠️ не отметил(а)",
            schedule_plan.choice_notes(plan, summary, "Алексей", day, "звук"),
        )
        free, _, _ = schedule_plan.candidates({
            **plan, "slots": {
                **plan["slots"], day: {"звук": [], "сборка": []},
            },
        }, summary, day, "звук")
        self.assertIn("Алексей", free)
        free, quiet, rest = schedule_plan.candidates(plan, summary, day, "сборка")
        # Алексей занят на «звук» — не предлагается (одна задача в день).
        self.assertNotIn("Алексей", free + quiet + rest)
        self.assertEqual(free, ["Глеб"])
        self.assertEqual(quiet, ["Дмитрий"])
        self.assertEqual(rest, ["Борис"])
        self.assertEqual(
            schedule_plan.busy_on(plan, day, "сборка"), {"Алексей": "звук"}
        )
        plan["slots"]["2026-11-01"]["звук"] = ["Борис"]
        notes = schedule_plan.choice_notes(plan, summary, "Борис", day, "сборка")
        self.assertIn("⚠️ не отметил(а) 08.11", notes)
        self.assertIn("⚠️ не приписан(а) к «сборка»", notes)
        self.assertIn("ℹ️ служил(а) 01.11", notes)
        notes = schedule_plan.choice_notes(plan, summary, "Дмитрий", day, "сборка")
        self.assertEqual(notes[0], "⚪ не отвечал(а) на опрос")
        self.assertIn("ℹ️ служит 15.11", notes)
        plan["slots"]["2026-11-15"] = {"звук": [], "сборка": []}
        self.assertIn("⚠️ 15.11 «звук»: никого", schedule_plan.gaps(plan))
        # Ответивший на неотмеченной дате (решение 16) — «°» и сноска.
        plan["slots"][day] = {"звук": ["Борис"], "сборка": []}
        text = schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
        self.assertIn("🗓 01.11\n  🎚️ звук\n    • Борис\n", text)
        self.assertIn("• Борис°", text)
        self.assertIn("° не отмечал(а) эту дату в опросе", text)

    def test_actual_date_answers_do_not_confirm_other_days_in_manual_editor(self):
        plan = self.draft()
        day = "2026-11-01"
        for task in plan["tasks"]:
            if task["name"] == "сборка":
                task["day"] = -3
        summary = readiness.summarize(self.registry, self.run, with_plan=False)
        plan["slots"] = {
            event_day: {"звук": [], "сборка": []}
            for event_day in plan["slots"]
        }
        for legacy, selected in (
            (False, day),
            (False, "2026-10-29"),
            (False, readiness.option_key("2026-10-29", "сборка")),
            (True, day),
        ):
            with self.subTest(legacy=legacy, selected=selected):
                summary.date_options = not legacy
                summary.answered["Алексей"] = [selected]
                summary.available["Алексей"] = [selected]
                free, _, rest = schedule_plan.candidates(
                    plan, summary, day, "сборка",
                )
                expected = legacy or selected != day
                self.assertEqual("Алексей" in free, expected)
                self.assertEqual("Алексей" in rest, not expected)
                notes = schedule_plan.choice_notes(
                    plan, summary, "Алексей", day, "сборка",
                )
                self.assertEqual(
                    "⚠️ не отметил(а) 29.10" in notes, not expected,
                )
                plan["slots"][day]["сборка"] = ["Алексей"]
                text = schedule_plan.plan_text("ЗВУК", plan, summary, TZ)
                self.assertEqual("• Алексей°" in text, not expected)
                plan["slots"][day]["сборка"] = []

    def test_served_days_counts_distinct_actual_dates(self):
        plan = {
            "slots": {
                "2026-11-01": {
                    "звук": ["Алексей"], "спевка": ["Алексей"],
                },
            },
            "tasks": [
                {"name": "звук", "day": 0},
                {"name": "спевка", "day": -3},
            ],
            "days": {},
        }
        people = [{"key": "Алексей", "day_offset": None}]
        self.assertEqual(
            schedule_plan.served_days(plan, people),
            {"Алексей": {date(2026, 11, 1), date(2026, 10, 29)}},
        )

    def test_excel_block_and_file(self):
        plan = self.draft()
        plan["slots"]["2026-11-01"] = {"звук": ["Алексей", "Борис"], "сборка": []}
        people = self.people()
        rows = schedule_plan.excel_rows(self.registry, plan, people)
        self.assertEqual(rows[0][:3], ["звук", "", "спевка"])
        self.assertEqual(rows[1][0], date(2026, 11, 1))
        self.assertEqual(rows[2][:2], ["звук", "Алексей"])
        self.assertEqual(rows[3][:2], ["", "Борис"])
        text = schedule_plan.excel_text(self.registry, self.service(), plan, people)
        self.assertIn("лист «НОЯБРЬ26»", text)
        self.assertIn("01.11: звук — Алексей, Борис; сборка — пусто", text)
        data = schedule_plan.excel_file(self.registry, self.service(), plan, people)
        sheet = load_workbook(BytesIO(data)).active
        self.assertEqual(sheet.title, "НОЯБРЬ26")
        self.assertEqual(sheet["A2"].number_format, "DD.MM.YYYY")
        # Файл читается тем же парсером, что и лист графика.
        path = Path(self.temp_dir.name) / "plan.xlsx"
        path.write_bytes(data)
        events = parse_service_events(
            path, date(2026, 11, 1), LOG, self.registry.service_catalog()
        )["sound"]
        by_day = {
            item.event_date: sorted(
                (row.task, row.name) for row in item.assignments
            )
            for item in events
        }
        self.assertEqual(
            by_day[date(2026, 11, 1)], [("звук", "Алексей"), ("звук", "Борис")]
        )
        self.assertEqual(
            by_day[date(2026, 11, 8)],
            sorted(
                (task, name)
                for task, keys in plan["slots"]["2026-11-08"].items()
                for name in keys
            ),
        )

    def test_task_day_goes_to_its_own_date_in_excel(self):
        self.registry.set_service_task_day(1001, "sound", "сборка", -4)
        plan = self.draft()
        plan["slots"]["2026-11-08"] = {"звук": ["Алексей"], "сборка": ["Дмитрий"]}
        people = self.people()
        rows = schedule_plan.excel_rows(self.registry, plan, people)
        dated = [row[0] for row in rows if isinstance(row[0], date)]
        # Среда — своим блоком перед своим воскресеньем.
        # 28.10 (к 01.11) — октябрь: не на листе ноября, а в тексте.
        self.assertEqual(
            dated[:3],
            [date(2026, 11, 1), date(2026, 11, 4), date(2026, 11, 8)],
        )
        plan["slots"]["2026-11-01"]["сборка"] = ["Дмитрий"]
        self.assertIn(
            "⚠️ ср 28.10 сборка — Дмитрий: это лист «ОКТЯБРЬ26»",
            schedule_plan.excel_text(
                self.registry, self.service(), plan, people
            ),
        )
        self.assertNotIn(
            date(2026, 10, 28),
            [r[0] for r in schedule_plan.excel_rows(self.registry, plan, people)],
        )
        path = Path(self.temp_dir.name) / "plan.xlsx"
        path.write_bytes(
            schedule_plan.excel_file(self.registry, self.service(), plan, people)
        )
        events = parse_service_events(
            path, date(2026, 11, 1), LOG, self.registry.service_catalog()
        )["sound"]
        by_day = {
            item.event_date: sorted((row.task, row.name) for row in item.assignments)
            for item in events
        }
        self.assertEqual(by_day[date(2026, 11, 4)], [("сборка", "Дмитрий")])
        self.assertEqual(by_day[date(2026, 11, 8)], [("звук", "Алексей")])
        # Разовый день человека главнее дня задачи и в файле.
        plan["days"] = {"2026-11-08": {"Дмитрий": 0}}
        dated = [
            row[0] for row in schedule_plan.excel_rows(self.registry, plan, people)
            if isinstance(row[0], date)
        ]
        self.assertNotIn(date(2026, 11, 4), dated)
        # Дмитрий не потерян: в файле — в блоке 08.11 вместе с Алексеем.
        path.write_bytes(
            schedule_plan.excel_file(self.registry, self.service(), plan, people)
        )
        moved = parse_service_events(
            path, date(2026, 11, 1), LOG, self.registry.service_catalog()
        )["sound"]
        self.assertEqual(
            next(
                sorted((row.task, row.name) for row in item.assignments)
                for item in moved if item.event_date == date(2026, 11, 8)
            ),
            [("звук", "Алексей"), ("сборка", "Дмитрий")],
        )
        self.assertIn(
            "08.11: звук — Алексей; сборка (ср 04.11) — Дмитрий (вс 08.11)",
            schedule_plan.excel_text(
                self.registry, self.service(), plan, people
            ),
        )
        plan["days"] = {}
        # «Ответственные»: среда из файла — в блоке своего воскресенья.
        blocks = schedule_plan.week_events(events, {"сборка": -4})
        first = next(b for b in blocks if b["date"] == date(2026, 11, 8))
        self.assertEqual(
            sorted((row.task, row.name) for row in first["assignments"]),
            [("звук", "Алексей"), ("сборка", "Дмитрий")],
        )
        self.assertEqual(first["days"], {"сборка": date(2026, 11, 4)})
        self.assertNotIn(date(2026, 11, 4), [b["date"] for b in blocks])
        # Дата без назначений не пропадает.
        empty = [ServiceEvent("sound", date(2026, 11, 15), ())]
        self.assertEqual(
            [b["date"] for b in schedule_plan.week_events(empty, {})],
            [date(2026, 11, 15)],
        )
        # Без дня задачи — события как в файле.
        self.assertIn(
            date(2026, 11, 4),
            [b["date"] for b in schedule_plan.week_events(events, {})],
        )

    def test_excel_rows_put_own_task_in_its_column(self):
        plan = {
            "service_id": "broadcast", "month": "2026-11",
            "dates": ["2026-11-01"],
            "tasks": [
                {"name": "Пульт", "needed": 1, "max": None},
                {"name": "Слайды", "needed": 1, "max": None},
            ],
            "slots": {"2026-11-01": {"Пульт": ["Ира"], "Слайды": ["Оля"]}},
        }
        rows = schedule_plan.excel_rows(self.registry, plan, [])
        self.assertEqual(rows[0], ["трансляция", "", "слайды"])
        self.assertEqual(rows[2], ["Пульт", "Ира", "Оля"])

    def test_excel_filled(self):
        events = [event(date(2026, 11, 1), ("звук", "Борис"))]
        self.assertTrue(schedule_plan.excel_filled(events, "sound", 2026, 11))
        self.assertFalse(schedule_plan.excel_filled(events, "sound", 2026, 12))
        self.assertFalse(schedule_plan.excel_filled(events, "kitchen", 2026, 11))

    def test_finish_run_after_early_approval_retries_summary_without_rebuilding(self):
        plan = self.draft()
        self.registry.approve_schedule_plan(1001, "sound", "2026-11", plan["slots"],
                                            chat_id=None, message_id=None)
        with unittest.mock.patch("bot.schedule_plan.ensure_plan") as build, \
                unittest.mock.patch("bot.readiness.notify_admins", side_effect=[False, True]) as notify:
            for delivered in (False, True, True):
                run = self.registry.get_readiness_run_by_id(self.run["id"])
                asyncio.run(readiness.finish_run(self.bot, self.registry, run, self.service(), TZ, 1001, LOG, 4096))
                self.assertEqual(self.registry.get_readiness_run_by_id(run["id"])["result_sent"], delivered)
            build.assert_not_called()
            self.assertEqual(notify.await_count, 2)
            self.assertIn("Ответили", notify.await_args.args[4])
            self.assertEqual(notify.await_args.kwargs["delivery_key"], f"result-{run['id']}")

    def test_finish_run_sends_plan_with_button(self):
        bot = fake_bot()
        run = self.registry.get_readiness_run_by_id(self.run["id"])
        asyncio.run(readiness.finish_run(
            bot, self.registry, run, self.service(), TZ, 1001, LOG, 4096,
        ))
        admin_call = next(
            call for call in bot.send_message.await_args_list
            if call.args[0] == 1001
        )
        self.assertIn("Опрос завершён", admin_call.args[1])
        self.assertIn("📋 Звук › График › Опрос", admin_call.args[1])
        buttons = [
            button.callback_data
            for row in admin_call.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("rdy:plan:sound:202611", buttons)
        self.assertIsNotNone(self.registry.get_schedule_plan("sound", "2026-11"))


    def test_failed_draft_is_retried_without_repeating_notice(self):
        bot = fake_bot()
        run = self.registry.get_readiness_run_by_id(self.run["id"])
        with unittest.mock.patch(
            "bot.schedule_plan.ensure_plan", side_effect=RuntimeError("db")
        ):
            for _ in range(2):
                asyncio.run(readiness.finish_run(
                    bot, self.registry, run, self.service(), TZ, 1001, LOG,
                    4096,
                ))
        admin_texts = [
            call.args[1] for call in bot.send_message.await_args_list
            if call.args[0] == 1001
        ]
        self.assertEqual(len(admin_texts), 1)
        self.assertIn("график составить пока не удалось", admin_texts[0])
        self.assertFalse(
            self.registry.get_readiness_run_by_id(run["id"])["result_sent"]
        )
        asyncio.run(readiness.finish_run(
            bot, self.registry, run, self.service(), TZ, 1001, LOG, 4096,
        ))
        self.assertTrue(
            self.registry.get_readiness_run_by_id(run["id"])["result_sent"]
        )
        self.assertIn("📋 Звук › График › Опрос", bot.send_message.await_args.args[1])

    def test_partial_publication_is_removed(self):
        plan = self.draft()
        bot = fake_bot()
        bot.delete_message = AsyncMock()
        bot.send_message.side_effect = [
            SimpleNamespace(message_id=31), RuntimeError("network"),
        ]
        with unittest.mock.patch(
            "bot.schedule_plan.publication_text", return_value="x " * 3000
        ):
            with self.assertRaises(RuntimeError):
                asyncio.run(schedule_plan.publish(
                    bot, self.registry, self.service(), plan, 1001, LOG, 4096,
                ))
        bot.delete_message.assert_awaited_once_with(-1005555, 31)
        self.assertIsNone(
            self.registry.get_schedule_plan("sound", "2026-11")["approved"]
        )


if __name__ == "__main__":
    unittest.main()

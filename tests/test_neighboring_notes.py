import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import schedule_editor, schedule_plan
from bot.replacement import assign_replacement
from bot.service_registry import ServiceRegistry
from tests.test_max_api import mock_max
from tests.test_schedule_plan import LOG, fake_bot


JAN = "2027-01-03"
DEC = "2026-12-27"
SHIFTED = "2026-12-30"
CURRENT = {"telegram": "Действующая версия", "max": "Действующая версия"}
STALE = {"telegram": "Предыдущая версия", "max": "Предыдущая версия"}


class NeighboringNotesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        registry = self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        registry.initialize(1001, -10001)
        registry.schedule_source_key = "source"
        registry.max_client, self.session, _ = mock_max()
        registry.redeem_max_link_code(registry.issue_max_link_code(1001, "assembly"), -9001, "Чат")
        await registry.max_client.deliver(registry, LOG)
        self.bot = fake_bot()
        self.service = registry.get_service("assembly")

    def approve(self, day, offset=0, notes=None):
        return self.registry.import_excel_plan(
            1001, "assembly", day[:7], dates=[day],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1}],
            slots={day: {"Ведущий": ["Иван"]}}, days={},
            approved_slot_days={day: {"Ведущий": {"Иван": offset}}},
            excel_schedule_notes=notes,
        )

    def status(self, day):
        plan = self.registry.get_schedule_plan("assembly", day[:7])
        return schedule_editor.publication_status(self.registry, self.service, day[:7], plan)

    async def publish(self, plan, **kwargs):
        self.registry.max_client._next_send.clear()
        self.session.request.reset_mock()
        return await schedule_plan.publish(
            self.bot, self.registry, self.service, plan, 1001, LOG, 4096, approved_only=True, **kwargs,
        )

    def moved_task(self):
        return self.registry.import_excel_plan(
            1001, "assembly", JAN[:7], dates=[JAN],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1, "day": 1}],
            slots={JAN: {"Ведущий": ["Иван"]}}, days={},
            approved_slot_days={JAN: {"Ведущий": {"Иван": 2}}},
        )

    async def publish_png(self, plan):
        self.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=55))
        self.registry.max_client.upload_image = AsyncMock(return_value="image-token")
        png = schedule_plan.plan_png(self.registry, plan)
        await self.publish(plan, mode="png", png_data=png)
        self.assertTrue(any("attachments" in call.kwargs["json"] for call in self.session.request.call_args_list))
        return png

    async def test_png_only_ignores_task_heading_after_every_assignee_moved(self):
        registry = self.registry
        plan = self.moved_task()
        png = await self.publish_png(plan)
        registry.save_schedule_notes("source", "1", [["assembly", "2027-01-04", "Вход", "А"]])
        self.assertEqual(schedule_plan.plan_png(registry, plan), png)
        self.assertEqual(self.status(JAN), CURRENT)
        registry.save_schedule_notes("source", "2", [["assembly", "2027-01-05", "Вход", "Б"]])
        self.assertNotEqual(schedule_plan.plan_png(registry, plan), png)
        self.assertEqual(self.status(JAN), STALE)

    async def test_only_telegram_retains_text_next_to_new_png(self):
        self.service["schedule_publication_switch"] = "add"
        plan = await self.publish(self.moved_task())
        await self.publish_png(plan)
        self.registry.save_schedule_notes("source", "1", [["assembly", "2027-01-04", "Вход", "А"]])
        self.assertEqual(self.status(JAN), {"telegram": STALE["telegram"], "max": CURRENT["max"]})

    async def test_text_keeps_task_heading_after_every_assignee_moved(self):
        await self.publish(self.moved_task())
        self.registry.save_schedule_notes("source", "1", [["assembly", "2027-01-04", "Вход", "А"]])
        self.assertEqual(self.status(JAN), STALE)

    async def test_disabling_task_does_not_remove_dates_from_published_text(self):
        registry = self.registry
        registry.save_schedule_notes("source", "1", [["assembly", "2027-01-04", "Вход", "справа"]])
        await self.publish(self.approve(JAN, 1))
        self.assertIn("справа", self.bot.send_message.await_args.args[1])
        registry.set_service_task_enabled(1001, "assembly", "Ведущий", False)
        self.assertEqual(self.status(JAN), CURRENT)
        registry.save_schedule_notes("source", "2", [["assembly", "2027-01-04", "Вход", "слева"]])
        self.assertEqual(self.status(JAN), STALE)
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]))
        registry.set_service_task_enabled(1001, "assembly", "Ведущий", True)
        registry.save_schedule_notes("source", "3", [])
        self.assertEqual(self.status(JAN), CURRENT)

    async def test_retained_png_preserves_its_dates_when_new_text_hides_task(self):
        self.service["schedule_publication_switch"] = "add"
        registry = self.registry
        await self.publish_png(self.approve(JAN, -4))
        registry.set_service_task_enabled(1001, "assembly", "Ведущий", False)
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]))
        registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        self.assertEqual(self.status(JAN), {"telegram": STALE["telegram"], "max": CURRENT["max"]})
        self.service["schedule_publication_switch"] = "replace"
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]))
        registry.save_schedule_notes("source", "2", [])
        self.assertEqual(self.status(JAN), CURRENT)

    async def test_in_flight_disable_keeps_first_draft_publication_dates(self):
        registry = self.registry
        self.service = {**self.service, "max_chat_id": None}
        plan = registry.save_schedule_draft(
            "assembly", JAN[:7], run_id=None, dates=[JAN], last_served={},
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1}],
            slots={JAN: {"Ведущий": ["Иван"]}}, days={JAN: {"Иван": -4}},
        )

        async def disable_task(*args, **kwargs):
            registry.set_service_task_enabled(1001, "assembly", "Ведущий", False)
            return self.bot.send_message.return_value

        self.bot.send_message.side_effect = disable_task
        await schedule_plan.publish(self.bot, registry, self.service, plan, 1001, LOG, 4096)
        self.assertEqual(self.status(JAN)["telegram"], CURRENT["telegram"])
        registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        self.assertEqual(self.status(JAN)["telegram"], STALE["telegram"])

    async def test_legacy_posts_use_approved_tasks_even_after_task_was_disabled(self):
        registry = self.registry
        await self.publish(self.approve(JAN, -4))
        with registry._connection() as db:
            db.execute("UPDATE schedule_plans SET baseline_json=NULL")
            db.execute("UPDATE max_messages SET schedule_note_days_json=NULL")
        registry.set_service_task_enabled(1001, "assembly", "Ведущий", False)
        self.assertEqual(self.status(JAN), CURRENT)
        self.approve(DEC, notes={SHIFTED: [("Зал", "2")]})
        self.assertEqual(self.status(JAN), STALE)

    async def test_max_replacement_and_republication_only_show_actual_and_source_days(self):
        registry = self.registry

        def change_heading(value):
            registry.save_schedule_notes("source", value, [["assembly", "2027-01-04", "Вход", value]])

        change_heading("справа")
        await self.publish(self.moved_task())
        self.assertIn("справа", self.session.request.call_args.kwargs["json"]["text"])
        registry.max_client._next_send.clear()
        await assign_replacement(
            self.bot, registry, self.service, date(2027, 1, 5), "Ведущий", "Иван", {"name": "Другой"},
            source="admin", actor_id=1001, admin_actor_id=1001, logger=LOG, report_limit=4096,
        )
        sent = self.session.request.call_args.kwargs["json"]["text"]
        self.assertIn("Другой", sent)
        self.assertNotIn("справа", sent)
        self.assertEqual(self.status(JAN), CURRENT)
        change_heading("слева")
        self.assertEqual(self.status(JAN), {"telegram": STALE["telegram"], "max": CURRENT["max"]})
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]), extra_text="Уточнение")
        sent = self.session.request.call_args.kwargs["json"]["text"]
        self.assertIn("Другой", sent)
        self.assertNotIn("слева", sent)
        self.assertEqual(self.status(JAN), CURRENT)
        change_heading("с торца")
        self.assertEqual(self.status(JAN), {"telegram": STALE["telegram"], "max": CURRENT["max"]})
        registry.save_schedule_notes("source", "4", [["assembly", "2027-01-05", "Вход", "А"]])
        self.assertEqual(self.status(JAN), STALE)

    async def check_empty_window(self, **task_fields):
        registry = self.registry
        registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        plan = registry.import_excel_plan(
            1001, "assembly", JAN[:7], dates=[JAN],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1, "window": [-4, 0], **task_fields}],
            slots={JAN: {"Ведущий": []}}, days={},
        )
        png = schedule_plan.plan_png(registry, plan)
        await self.publish(plan)
        self.assertIn("справа", self.bot.send_message.await_args.args[1])
        self.assertIn("справа", self.session.request.call_args.kwargs["json"]["text"])
        self.assertEqual(self.status(JAN), CURRENT)
        registry.save_schedule_notes("source", "2", [["assembly", SHIFTED, "Вход", "слева"]])
        self.assertNotEqual(schedule_plan.plan_png(registry, plan), png)
        self.assertEqual(self.status(JAN), STALE)

    async def test_empty_window_shows_notes_on_its_start_date(self):
        await self.check_empty_window(default_day=-4)

    async def test_empty_legacy_window_without_default_day_keeps_start_date(self):
        await self.check_empty_window()

    def window_plan(self, *names, days=None):
        return self.registry.import_excel_plan(
            1001, "assembly", JAN[:7], dates=[JAN],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 2, "window": [-4, 0]}],
            slots={JAN: {"Ведущий": list(names)}}, days={JAN: days} if days else {},
        )

    async def test_flexible_window_png_tracks_start_even_without_default_day(self):
        plan = self.window_plan("Иван")
        png = await self.publish_png(plan)
        self.registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        self.assertNotEqual(schedule_plan.plan_png(self.registry, plan), png)
        self.assertEqual(self.status(JAN), STALE)

    async def test_mixed_window_text_and_combined_publication_keep_start_and_fixed_date(self):
        self.service["schedule_publication_switch"] = "add"
        registry = self.registry
        registry.save_schedule_notes("source", "1", [
            ["assembly", SHIFTED, "Вход", "справа"], ["assembly", "2027-01-01", "Зал", "первый"],
        ])
        plan = self.window_plan("Иван", "Павел", days={"Павел": -2})
        await self.publish(plan)
        for text in (self.bot.send_message.await_args.args[1], self.session.request.call_args.kwargs["json"]["text"]):
            self.assertIn("справа", text)
            self.assertIn("первый", text)
        registry.save_schedule_notes("source", "2", [["assembly", "2027-01-01", "Зал", "первый"]])
        self.assertEqual(self.status(JAN), STALE)
        png = await self.publish_png(registry.get_schedule_plan("assembly", JAN[:7]))
        self.assertTrue(any("первый" in call.kwargs["json"].get("text", "")
                            for call in self.session.request.call_args_list))
        self.assertEqual(self.status(JAN), CURRENT)
        registry.save_schedule_notes("source", "3", [])
        self.assertNotEqual(schedule_plan.plan_png(registry, plan), png)
        self.assertEqual(self.status(JAN), STALE)

    async def test_fixed_window_excludes_start_when_every_assignee_has_moved(self):
        plan = self.window_plan("Иван", days={"Иван": -2})
        png = await self.publish_png(plan)
        self.registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        self.assertEqual(schedule_plan.plan_png(self.registry, plan), png)
        self.assertEqual(self.status(JAN), CURRENT)
        self.registry.save_schedule_notes("source", "2", [["assembly", "2027-01-01", "Вход", "слева"]])
        self.assertNotEqual(schedule_plan.plan_png(self.registry, plan), png)
        self.assertEqual(self.status(JAN), STALE)

    async def test_png_keeps_the_configured_date_of_an_empty_task(self):
        registry = self.registry
        plan = registry.import_excel_plan(
            1001, "assembly", JAN[:7], dates=[JAN],
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1, "day": 1}],
            slots={JAN: {"Ведущий": []}}, days={},
        )
        png = await self.publish_png(plan)
        registry.save_schedule_notes("source", "1", [["assembly", "2027-01-04", "Вход", "А"]])
        self.assertNotEqual(schedule_plan.plan_png(registry, plan), png)
        self.assertEqual(self.status(JAN), STALE)

    async def test_changed_previous_sheet_invalidates_both_channels_until_republication(self):
        self.approve(DEC, notes={SHIFTED: [("Вход", "справа")]})
        await self.publish(self.approve(JAN, -4, notes={JAN: [("Зал", "2")]}))
        original = self.registry.get_schedule_plan("assembly", JAN[:7])
        self.assertEqual(self.status(JAN), CURRENT)
        self.approve(DEC, notes={SHIFTED: [("Вход", "слева")], JAN: [("Зал", "3")]})
        self.assertEqual(self.status(JAN), STALE)
        latest = self.registry.get_schedule_plan("assembly", JAN[:7])
        for field in ("approved", "approved_at", "telegram_approved_at", "max_approved_at"):
            self.assertEqual(latest[field], original[field])
        self.assertFalse(latest["draft_changed"])
        await self.publish(latest)
        self.assertEqual(self.status(JAN), CURRENT)
        sent = self.session.request.call_args.kwargs["json"]["text"]
        self.assertIn("слева", sent)
        self.assertIn("Зал (03.01) — 2", sent)
        self.approve(DEC, notes={})
        self.assertEqual(self.status(JAN), STALE)

    async def test_next_sheet_only_invalidates_the_actual_assignment_day(self):
        await self.publish(self.approve(DEC, 6))
        self.approve(JAN, notes={JAN: [("Начало", "10:00")]})
        self.assertEqual(self.status(DEC), CURRENT)
        self.approve(JAN, notes={"2027-01-02": [("Начало", "11:00")]})
        self.assertEqual(self.status(DEC), STALE)

    async def test_first_publication_rechecks_notes_after_telegram_send(self):
        registry = self.registry
        registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        plan = self.approve(JAN, -4)

        async def change_notes(*args, **kwargs):
            registry.save_schedule_notes("source", "2", [["assembly", SHIFTED, "Вход", "слева"]])
            return self.bot.send_message.return_value

        self.bot.send_message.side_effect = change_notes
        result = await self.publish(plan)
        self.assertIn("справа", self.bot.send_message.await_args.args[1])
        self.assertIn("справа", self.session.request.call_args.kwargs["json"]["text"])
        self.assertTrue(result["publication_stale"])
        self.assertEqual(self.status(JAN), STALE)
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]))
        self.assertEqual(self.status(JAN), CURRENT)

    async def test_max_only_rechecks_first_delivery_when_a_note_was_added_before_queueing(self):
        registry = self.registry
        registry.set_group_chat(1001, "assembly", None, enabled=True)
        self.service = registry.get_service("assembly")
        plan = self.approve(JAN, -4)
        save = registry.save_schedule_publication

        def change_notes(*args, **kwargs):
            self.approve(DEC, notes={SHIFTED: [("Вход", "слева")]})
            return save(*args, **kwargs)

        with patch.object(registry, "save_schedule_publication", side_effect=change_notes):
            await self.publish(plan)
        self.bot.send_message.assert_not_awaited()
        self.assertNotIn("слева", self.session.request.call_args.kwargs["json"]["text"])
        self.assertEqual(self.status(JAN), {"telegram": None, "max": STALE["max"]})
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]))
        self.assertEqual(self.status(JAN), {"telegram": None, "max": CURRENT["max"]})

    async def test_first_draft_approval_detects_deleted_notes_in_flight(self):
        registry = self.registry
        registry.save_schedule_notes("source", "1", [["assembly", SHIFTED, "Вход", "справа"]])
        plan = registry.save_schedule_draft(
            "assembly", JAN[:7], run_id=None, dates=[JAN], last_served={},
            tasks=[{"name": "Ведущий", "needed": 1, "max": 1}],
            slots={JAN: {"Ведущий": ["Иван"]}}, days={JAN: {"Иван": -4}},
        )

        async def change_notes(*args, **kwargs):
            registry.save_schedule_notes("source", "2", [])
            return self.bot.send_message.return_value

        self.bot.send_message.side_effect = change_notes
        registry.max_client._next_send.clear()
        await schedule_plan.publish(self.bot, registry, self.service, plan, 1001, LOG, 4096)
        self.assertEqual(self.status(JAN), STALE)

    async def test_refresh_matches_source_sunday_and_legacy_day_overrides(self):
        registry = self.registry
        plan = registry.import_excel_plan(
            1001, "assembly", JAN[:7], dates=[JAN],
            tasks=[{"name": "Ведущий", "needed": 1}],
            slots={JAN: {"Ведущий": ["Иван"]}}, days={JAN: {"Иван": -4}},
        )
        await self.publish(plan)
        registry.save_schedule_notes("source", "1", [["assembly", JAN, "Вход", "А"]])
        self.assertEqual(self.status(JAN), STALE)
        await self.publish(registry.get_schedule_plan("assembly", JAN[:7]))
        self.assertEqual(self.status(JAN), CURRENT)
        self.approve(DEC, notes={SHIFTED: [("Начало", "9:00")]})
        self.assertEqual(self.status(JAN), STALE)

    async def test_refresh_ignores_other_sources_services_and_unchanged_dates(self):
        registry = self.registry
        rows = [["assembly", SHIFTED, "Вход", "Б"]]
        registry.save_schedule_notes("source", "1", rows)
        await self.publish(self.approve(JAN, -4))
        registry.save_schedule_notes("other", "2", rows)
        registry.save_schedule_notes("source", "3", rows + [["sound", SHIFTED, "Зал", "2"]])
        self.assertEqual(self.status(JAN), CURRENT)
        with patch.object(registry, "_audit", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.approve(DEC, notes={})
        self.assertEqual(self.status(JAN), CURRENT)
        registry.save_schedule_notes("source", "4", [])
        self.assertEqual(self.status(JAN), STALE)

    async def test_legacy_max_delivery_migrates_and_keeps_stale_flag_on_restart(self):
        registry = self.registry
        await self.publish(self.approve(JAN, -4))
        with registry._connection() as db:
            db.execute("ALTER TABLE max_messages DROP COLUMN schedule_notes_stale")
            db.execute("ALTER TABLE max_messages DROP COLUMN schedule_note_days_json")
            db.execute("UPDATE max_messages SET schedule_approved_at=NULL")
        registry.initialize(1001, -10001)
        self.assertEqual(self.status(JAN), CURRENT)
        self.approve(DEC, notes={SHIFTED: [("Зал", "2")]})
        registry.initialize(1001, -10001)
        self.assertEqual(self.status(JAN), STALE)
        with registry._connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

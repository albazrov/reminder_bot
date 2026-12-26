import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot import schedule_editor, schedule_plan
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

    async def publish(self, plan):
        self.registry.max_client._next_send.clear()
        self.session.request.reset_mock()
        return await schedule_plan.publish(
            self.bot, self.registry, self.service, plan, 1001, LOG, 4096, approved_only=True,
        )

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
            db.execute("UPDATE max_messages SET schedule_approved_at=NULL")
        registry.initialize(1001, -10001)
        self.assertEqual(self.status(JAN), CURRENT)
        self.approve(DEC, notes={SHIFTED: [("Зал", "2")]})
        registry.initialize(1001, -10001)
        self.assertEqual(self.status(JAN), STALE)
        with registry._connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

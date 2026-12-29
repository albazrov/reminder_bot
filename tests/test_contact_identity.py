"""Names shared by multiple accounts must not pick a recipient by row order."""
import asyncio
from datetime import date, datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bot import app
from bot.admin_report import report_text
from bot.identity_rehearsal import prepare_test_catalog
from bot.personal_reminders import personal_reminder_forecast
from bot.presentation import unambiguous_contacts
from bot.service_registry import ServiceRegistry


class ContactIndexTest(unittest.TestCase):
    def test_conflict_stays_unresolved_even_after_another_copy(self):
        first = {"task": "звук", "name": "А", "telegram_id": 111}
        second = dict(first, telegram_id=222)
        other = dict(first, task="сборка")
        for rows in ([first, second, first, other], [second, first, second, other]):
            self.assertEqual(unambiguous_contacts(rows), {("сборка", "А"): other})
            self.assertEqual(unambiguous_contacts(rows, by_task=False), {})
        self.assertEqual(unambiguous_contacts([first, other], by_task=False), {"А": first})


class ContactIdentityTest(unittest.TestCase):
    day = date(2027, 1, 3)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.registry = r = ServiceRegistry(self.root / "registry.sqlite3")
        r.initialize(1001, -10001)
        r.set_group_chat(1001, "sound", -10055, enabled=True)
        r.set_responsible_contact(1001, "sound", "звук", "А", 111)
        slots = {self.day.isoformat(): {"звук": ["А"]}}
        r.save_schedule_draft(
            "sound", "2027-01", run_id=None, dates=list(slots),
            tasks=[{"name": "звук", "needed": 1}], slots=slots, last_served={},
        )
        r.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        with r._connection() as db:
            db.execute(
                "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                "VALUES ('sound','звук','А',222,1001,CURRENT_TIMESTAMP)"
            )
        with r._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_at='2025-01-03T00:00:00'")
        prepare_test_catalog(r, revision="a" * 40)
        self.credentials = SimpleNamespace(admin_tg_id=1001, yandex_public_url="unused")
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.rules = {}
        for account in (111, 222):
            r.set_user_notifications_enabled(account, "sound", True)
            text_id = r.ensure_user_text(account, "sound", "звук")
            self.rules[account] = r.add_schedule(text_id, 1, "18:00")["id"]

    def report(self):
        return report_text(
            self.registry, self.registry.get_service("sound"), self.day,
            {"звук": ["А"]}, 1001, 3500,
        )

    def forecast(self):
        return "\n".join(personal_reminder_forecast(
            self.registry, 1001, "sound", date(2027, 1, 1), datetime(2027, 1, 1, tzinfo=timezone.utc),
        ))

    def deliver(self):
        logger = MagicMock()
        for rule in self.rules.values():
            asyncio.run(app._process_user_reminder_schedule(
                self.bot, self.credentials, self.root, timezone.utc, self.registry, rule,
                logger, logger, run_date=date(2027, 1, 2),
            ))
        logger.exception.assert_not_called()

    def test_name_alone_does_not_authorize_mentions_or_personal_reminders(self):
        self.assertNotIn("LINK:", self.report())
        self.assertNotIn("запланировано", self.forecast())
        with patch.object(app, "_next_sunday_in_tz", return_value=self.day), patch.object(
            app, "_load_service_task_assignments", new=AsyncMock(return_value={"звук": ["А"]}),
        ):
            preview = asyncio.run(app._prepare_service_test_previews(
                "sound", self.credentials, self.root, timezone.utc, self.registry, MagicMock(),
            ))
        self.assertNotIn("LINK:", preview["group_text"])
        self.assertEqual(preview["personal_messages"][0]["telegram_id"], "")
        self.deliver()
        self.bot.send_message.assert_not_awaited()
        for rule in self.rules.values():
            self.assertFalse(self.registry.is_user_reminder_delivered(rule, self.day.isoformat()))

    def test_explicit_approved_owner_takes_precedence_over_ambiguous_contacts(self):
        owner = {"sunday": self.day.isoformat(), "date": self.day.isoformat(), "task": "звук",
                 "key": "А", "name": "А", "telegram_id": 111}
        with self.registry._connection() as db:
            db.execute("UPDATE schedule_plans SET approved_one_off_json=?", (json.dumps([owner]),))
        self.assertIn("LINK:111:", self.report())
        self.assertEqual(self.forecast().count("запланировано"), 1)
        self.deliver()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], 111)
        self.assertTrue(self.registry.is_user_reminder_delivered(self.rules[111], self.day.isoformat()))
        self.assertFalse(self.registry.is_user_reminder_delivered(self.rules[222], self.day.isoformat()))

    def test_explicit_regular_slot_delivers_to_only_the_selected_namesake(self):
        slots = {self.day.isoformat(): {"звук": ["А · 111"]}}
        r = self.registry
        r.save_schedule_draft("sound", "2027-01", run_id=None, dates=list(slots),
                              tasks=[{"name": "звук", "needed": 1}], slots=slots, last_served={})
        r.approve_schedule_plan(1001, "sound", "2027-01", slots, chat_id=None, message_id=None)
        self.assertIn("LINK:111:", self.report())
        self.deliver()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.args[0], 111)

    def test_roster_alias_cannot_turn_an_ambiguous_contact_into_a_proven_owner(self):
        r = self.registry
        with r._connection() as db:
            db.execute(
                "INSERT INTO service_members(service_id,name,telegram_id,source,updated_at) "
                "VALUES ('sound','Б',222,'manual',CURRENT_TIMESTAMP)"
            )
        self.assertEqual({p["key"] for p in r.readiness_people("sound")}, {"А", "Б"})
        self.assertNotIn("LINK:", self.report())
        self.assertNotIn("запланировано", self.forecast())
        for account in self.rules:
            with self.assertRaises(PermissionError):
                r.set_confirmation("sound", self.day.isoformat(), "звук", account, "confirmed")
        self.deliver()
        self.bot.send_message.assert_not_awaited()

    def test_only_contact_does_not_inherit_the_other_members_approved_slot(self):
        r = self.registry
        with r._connection() as db:
            db.execute("DELETE FROM responsible_contacts WHERE telegram_id=111")
            db.execute("UPDATE service_members SET tasks_manual=1, tasks_json='[]' WHERE telegram_id=111")
        self.assertEqual(r.get_responsible_contact("sound", "звук", "А")["telegram_id"], 222)
        self.assertNotIn("LINK:", self.report())
        self.assertNotIn("запланировано", self.forecast())
        self.deliver()
        self.bot.send_message.assert_not_awaited()

    def test_merged_roster_alias_cannot_authorize_the_only_task_contact(self):
        r = self.registry
        with r._connection() as db:
            db.execute("DELETE FROM responsible_contacts WHERE telegram_id=222")
            db.execute("DELETE FROM service_members WHERE service_id='sound'")
            db.executemany(
                "INSERT INTO service_members(service_id,name,telegram_id,source,updated_at) "
                "VALUES ('sound',?,222,'manual',CURRENT_TIMESTAMP)",
                [("Б",), ("А",)],
            )
        self.assertEqual(
            {p["name"]: p["telegram_id"] for p in r.readiness_people("sound")},
            {"Б": 222, "А": 111},
        )
        self.assertEqual(r.get_responsible_contact("sound", "звук", "А")["telegram_id"], 111)
        report = self.report()
        self.assertNotIn("LINK:", report)
        self.assertNotIn("уведомления включены", report)
        forecast = self.forecast()
        self.assertNotIn("запланировано", forecast)
        self.assertIn("А\nНе отправляется: нет привязки Telegram", forecast)
        self.deliver()
        self.bot.send_message.assert_not_awaited()

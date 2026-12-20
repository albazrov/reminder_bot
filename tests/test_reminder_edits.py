import asyncio
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from bot import app, reminder_edits, schedule_plan
from bot.service_registry import ServiceRegistry


class EditReminderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.r = ServiceRegistry(Path(tmp.name) / "registry.sqlite3")
        self.r.initialize(1001, -101)
        self.r.set_group_chat(1001, "sound", -111, enabled=True)
        self.rule = self.r.list_group_reminders("sound")[0]
        self.service = self.r.get_service("sound")
        self.day = date(2026, 12, 20)
        self.sent = self.day - timedelta(days=1)
        self.bot = AsyncMock()
        self.logger = MagicMock()
        self.preview = AsyncMock(return_value={
            "event_date": self.day.isoformat(), "text": "Updated", "has_data": True,
        })
        for i, name in enumerate(("Alice", "Bob", "Clara"), 501):
            self.r.set_responsible_contact(1001, "sound", "звук", name, i)

    def capture(self, hours=None, elapsed=0):
        reminder_edits.remember(
            self.r, self.service, self.rule, [(-111, 321)], self.day, None, self.sent,
            hours, datetime.now(timezone.utc) - timedelta(hours=elapsed), self.logger,
        )

    def change(self, old="Alice", new="Bob", user=502):
        self.r.set_replacement(
            "sound", self.day.isoformat(), "звук", old, new, user, "", "admin", 1001,
        )

    def refresh(self):
        asyncio.run(reminder_edits.refresh(self.bot, self.r, self.preview, self.day, self.logger))

    def test_edit_once_per_change_and_use_original_date(self):
        self.capture()
        self.refresh()
        self.preview.assert_not_called()
        self.change()
        self.refresh()
        self.refresh()
        self.preview.assert_awaited_once_with(self.rule["id"], (self.day, self.sent, None))
        self.bot.edit_message_text.assert_awaited_once()
        kwargs = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual((kwargs["chat_id"], kwargs["message_id"]), (-111, 321))
        self.change("Bob", "Clara", 503)
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.bot.send_message.assert_not_called()

    def test_edit_long_message_after_topic_fallback(self):
        route = dict(self.service, group_thread_id=12)
        refs = []
        reminder_edits.capture(refs, route, MagicMock(message_id=321), -111, None)
        reminder_edits.remember(
            self.r, route, self.rule, refs, self.day, None, self.sent,
            None, datetime.now(timezone.utc), self.logger,
        )
        self.preview.return_value["text"] = "Updated " * 100
        self.change()
        self.refresh()
        self.assertGreater(len(self.bot.edit_message_text.await_args.kwargs["text"]), 500)

    def test_referenced_sunday_across_dates_and_services(self):
        weekday = self.day - timedelta(days=3)
        self.preview.return_value["event_date"] = weekday.isoformat()
        for service, message in (("order", 17), ("sound", 18)):
            reminder_edits.remember(
                self.r, self.service, self.rule, [(-111, message)], weekday, None, self.sent,
                None, datetime.now(timezone.utc), self.logger,
                (self.day.isoformat(), self.sent.isoformat(), (((service, None, True), "approved"),)),
            )
        self.change()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 18)
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE service_replacements SET service_id='order'")
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 17)

    def test_disabled_rule(self):
        self.capture()
        self.change()
        self.r.update_group_reminder(1001, self.rule["id"], enabled=False)
        self.refresh()
        self.preview.assert_not_called()

    def test_expired_target(self):
        self.capture(1, 2)
        self.change()
        self.refresh()
        self.preview.assert_not_called()
        self.bot.edit_message_text.assert_not_called()

    def test_route_changed_while_rendering(self):
        self.capture()
        self.change()

        async def change_route(*args):
            self.r.set_group_chat(1001, "sound", -222, enabled=True)
            return self.preview.return_value

        self.preview.side_effect = change_route
        self.refresh()
        self.preview.assert_awaited_once()
        self.bot.edit_message_text.assert_not_called()

    def test_render_approved_date_after_replacement_instead_of_next_occurrence(self):
        slots = {self.day.isoformat(): {"звук": ["Alice"]}}
        self.r.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.r, "sound"), slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.capture()
        self.change()
        credentials = MagicMock(admin_tg_id=1001, yandex_public_url="")

        async def render(rule, occurrence):
            return await app.get_group_reminder_preview(
                rule, credentials, self.r.path.parent, timezone.utc, self.r, self.logger,
                saved_occurrence=occurrence,
            )

        self.preview = render
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Bob", text)
        self.assertNotIn("Alice", text)

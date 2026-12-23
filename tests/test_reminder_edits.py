import asyncio
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest

from bot import app, reminder_edits, reminder_journal, schedule_plan
from bot.report_server import message_body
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

    def capture(self, hours=None, elapsed=0, *, message_id=321):
        reminder_edits.remember(
            self.r, reminder_edits.delivery_route(self.r, self.service), self.rule, [(-111, message_id)],
            self.day, None, self.sent,
            hours, datetime.now(timezone.utc) - timedelta(hours=elapsed), self.logger,
        )

    def change(self, old="Alice", new="Bob", user=502):
        self.r.set_replacement(
            "sound", self.day.isoformat(), "звук", old, new, user, "", "admin", 1001,
        )

    def refresh(self):
        asyncio.run(reminder_edits.refresh(self.bot, self.r, self.preview, self.day, self.logger))

    def test_edit_before_recovery_updates_deferred_receipt(self):
        self.bot.send_message.return_value = SimpleNamespace(message_id=321)
        tracked = reminder_journal.telegram_sender(
            self.r, self.bot.send_message, "sound", self.rule["id"], self.day, "manual", None, self.logger,
        )
        with patch.object(reminder_journal, "enqueue", side_effect=sqlite3.OperationalError("locked")):
            asyncio.run(tracked(-111, "Original"))
            self.capture()
            self.change()
            self.refresh()
        self.r = ServiceRegistry(self.r.path)
        self.r.initialize(1001, -101)
        reminder_journal.recover_interrupted(self.r)
        self.refresh()
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Updated")
            self.assertEqual(db.execute("SELECT count(*) FROM reminder_journal_events WHERE status='edited'").fetchone()[0], 1)
        self.bot.edit_message_text.assert_awaited_once()

    def test_failed_receipt_edit_recovers_in_primary_before_acknowledgement(self):
        self.bot.send_message.return_value = SimpleNamespace(message_id=321)
        tracked = reminder_journal.telegram_sender(
            self.r, self.bot.send_message, "sound", self.rule["id"], self.day, "manual", None, self.logger,
        )
        with patch.object(reminder_journal, "enqueue", side_effect=sqlite3.OperationalError("locked")):
            asyncio.run(tracked(-111, "Original"))
        spool = sqlite3.connect(reminder_journal._receipt_file(self.r))
        self.addCleanup(spool.close)
        spool.execute("""CREATE TRIGGER fail_body BEFORE UPDATE OF body ON receipts
                      BEGIN SELECT RAISE(FAIL, 'busy'); END""")
        self.capture()
        self.change()
        self.refresh()
        self.refresh()
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Updated")
            self.assertGreater(db.execute("SELECT checked_revision FROM reminder_edit_targets").fetchone()[0], 0)
        self.bot.edit_message_text.assert_awaited_once()

    def test_expiry_placeholder_cannot_ack_edit_while_spool_locked(self):
        self.bot.send_message.return_value = SimpleNamespace(message_id=321)
        tracked = reminder_journal.telegram_sender(
            self.r, self.bot.send_message, "sound", self.rule["id"], self.day, "manual", 1, self.logger,
        )
        with patch.object(reminder_journal, "enqueue", side_effect=sqlite3.OperationalError("locked")):
            asyncio.run(tracked(-111, "Original"))
        self.r.record_group_reminder_messages("sound", self.rule["id"], str(self.day), ((-111, 321),), 1)
        reminder_edits.remember(
            self.r, reminder_edits.delivery_route(self.r, self.service), self.rule, [(-111, 321)],
            self.day, None, self.sent, 1, tracked.accepted_at - timedelta(seconds=5), self.logger,
            delivered_at=tracked.accepted_at,
        )
        self.change()
        spool = sqlite3.connect(reminder_journal._receipt_file(self.r))
        self.addCleanup(spool.close)
        with spool:
            spool.execute("BEGIN EXCLUSIVE")
            self.refresh()
            deadline = tracked.accepted_at.replace(microsecond=0) + timedelta(days=7)
            self.assertEqual(self.r.pending_telegram_edits[-111, 321][2], deadline)
            reminder_edits._flush_confirmed_edits(self.r, deadline - timedelta(days=1), self.logger)
            self.assertEqual(self.r.pending_telegram_edits[-111, 321][0], "<b>Updated</b>")
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT checked_revision FROM reminder_edit_targets").fetchone()[0], 0)
            db.execute("DELETE FROM reminder_edit_targets")
        reminder_journal.reconcile_telegram(self.r)
        self.refresh()
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Updated")
        self.bot.send_message.assert_awaited_once()
        self.bot.edit_message_text.assert_awaited_once()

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

    def capture_journal(self, message_id=321):
        self.capture(message_id=message_id)
        with self.r._connection(notify=False) as db:
            delivery = reminder_journal.enqueue(
                db, "sound", self.rule["id"], self.day, "telegram", "manual", None,
            )
            reminder_journal.set_body(db, delivery, "Original")
            reminder_journal.sent(db, delivery, -111, message_id)
            return db.execute("SELECT body_until FROM reminder_journal WHERE id=?", (delivery,)).fetchone()[0]

    def fail_edit_history(self):
        with self.r._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER fail_edit_history BEFORE INSERT ON reminder_journal_events
                          WHEN NEW.status='edited' BEGIN SELECT RAISE(ROLLBACK, 'PRIVATE'); END""")

    def test_edit_waits_for_durable_telegram_receipt_across_restart(self):
        self.bot.send_message.return_value = SimpleNamespace(message_id=321)
        tracked = reminder_journal.telegram_sender(
            self.r, self.bot.send_message, "sound", self.rule["id"], self.day, "manual", 2, self.logger,
        )
        with patch.object(reminder_journal, "_accept", side_effect=sqlite3.OperationalError("busy")) as accept:
            asyncio.run(tracked(-111, "Original"))
            self.assertEqual(accept.call_count, 2)
            self.r.capture_group_reminder_messages("sound", self.rule["id"], self.day.isoformat(), ((-111, 321),), 2)
            self.capture(2)
            self.change()
            self.refresh()
            self.refresh()
            with self.r._connection(notify=False) as db:
                delivery, sent = db.execute("SELECT delivery_id,sent_at FROM telegram_pending_receipts").fetchone()
                pending = db.execute("SELECT delivery_id,body FROM pending_reminder_edits").fetchone()
                self.assertEqual(tuple(pending), (delivery, "Updated"))
                self.assertGreater(db.execute("SELECT checked_revision FROM reminder_edit_targets").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Original")
            self.change("Bob", "Clara", 503)
            self.preview.return_value["text"] = "Clara"
            save = reminder_edits._queue_journal_edit
            with patch.object(reminder_edits, "_queue_journal_edit",
                              side_effect=[sqlite3.OperationalError("busy"), unittest.mock.DEFAULT],
                              wraps=save):
                self.refresh()
            self.r = ServiceRegistry(self.r.path)
            self.r.initialize(1001, -101)
            reminder_journal.recover_interrupted(self.r)
            self.refresh()
        reminder_journal.recover_interrupted(self.r)
        self.refresh()
        self.refresh()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertEqual(self.preview.await_count, 2)
        report = message_body(self.r.path, delivery)
        self.assertEqual(report["body"], "Clara")
        self.assertEqual(report["body_until"], reminder_journal.stamp(datetime.fromisoformat(sent) + timedelta(days=7)))
        with self.r._connection(notify=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM pending_reminder_edits").fetchone())
            self.assertEqual(db.execute(
                "SELECT count(*) FROM reminder_journal_events WHERE status='edited'"
            ).fetchone()[0], 1)

    def test_unreconciled_receipts_hide_and_prune_both_channels_after_seven_days(self):
        sent = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=8)
        deadline = sent + timedelta(days=7)
        with self.r._connection(notify=False) as db:
            tg = reminder_journal.enqueue(db, "sound", self.rule["id"], self.day, "telegram", "manual", 2)
            mx = reminder_journal.enqueue(db, "sound", self.rule["id"], self.day, "max", "manual", 2)
            for delivery in (tg, mx):
                reminder_journal.set_body(db, delivery, "Original")
            db.execute("INSERT INTO telegram_pending_receipts VALUES(?,?,?,?)",
                       (tg, -111, 321, reminder_journal.stamp(sent)))
            db.execute("INSERT INTO max_pending_receipts VALUES(?,?,?,?)",
                       (mx, -222, "mid", reminder_journal.stamp(sent)))
            reminder_edits._queue_journal_edit(db, (-111, 321), "Updated", deadline)
            self.assertFalse(db.execute("SELECT 1 FROM pending_reminder_edits").fetchone())
            reminder_edits._queue_journal_edit(db, (-111, 321), "Updated", sent + timedelta(hours=1))
        self.r.pending_telegram_receipts[tg] = (-111, 321, sent)
        for delivery in (tg, mx):
            report = message_body(self.r.path, delivery)
            self.assertTrue(report["expired"])
            self.assertIsNone(report["body"])
            self.assertEqual(report["body_until"], reminder_journal.stamp(deadline))
        with patch.object(reminder_journal, "_accept", side_effect=sqlite3.OperationalError("busy")):
            reminder_journal.prune_bodies(self.r, deadline - timedelta(seconds=1))
            with self.r._connection(notify=False) as db:
                self.assertEqual(db.execute("SELECT count(body) FROM reminder_journal").fetchone()[0], 2)
                self.assertTrue(db.execute("SELECT 1 FROM pending_reminder_edits").fetchone())
            reminder_journal.prune_bodies(self.r, deadline)
        with self.r._connection(notify=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM pending_reminder_edits").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM reminder_journal WHERE body IS NOT NULL").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM telegram_pending_receipts").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM max_pending_receipts").fetchone())
        reminder_journal.recover_interrupted(self.r)
        self.refresh()
        for delivery in (tg, mx):
            self.assertIsNone(message_body(self.r.path, delivery)["body"])

    def test_journal_rollback_does_not_repeat_confirmed_edits_or_stop_the_batch(self):
        deadlines = [self.capture_journal(message_id) for message_id in (321, 322)]
        self.fail_edit_history()
        self.change()
        self.bot.edit_message_text.side_effect = [
            True, TelegramBadRequest(method=None, message="message is not modified"),
        ]
        self.refresh()
        self.assertCountEqual(
            [call.kwargs["message_id"] for call in self.bot.edit_message_text.await_args_list],
            [321, 322],
        )
        self.assertEqual(self.logger.warning.call_count, 2)
        self.assertNotIn("PRIVATE", str(self.logger.mock_calls))
        with self.r._connection(notify=False) as db:
            revisions = db.execute("SELECT checked_revision FROM reminder_edit_targets").fetchall()
            self.assertEqual(len(revisions), 2)
            self.assertTrue(all(row[0] > 0 for row in revisions))
            self.assertEqual(db.execute("SELECT count(*) FROM reminder_journal WHERE body='Original'").fetchone()[0], 2)
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        with self.r._connection(notify=False) as db:
            db.execute("DROP TRIGGER fail_edit_history")
            saved = db.execute("SELECT edited_at FROM pending_reminder_edits ORDER BY delivery_id").fetchall()
            self.assertEqual(len(saved), 2)
            db.execute("DELETE FROM reminder_edit_targets")
        self.r = ServiceRegistry(self.r.path)
        self.r.initialize(1001, -101)
        self.preview.return_value["text"] = "Not the confirmed edit"
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertEqual(self.preview.await_count, 2)
        with self.r._connection(notify=False) as db:
            rows = db.execute("SELECT body,body_until FROM reminder_journal ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("Updated", until) for until in deadlines])
            events = db.execute("""SELECT at FROM reminder_journal_events WHERE status='edited'
                                   ORDER BY delivery_id""").fetchall()
            self.assertEqual([row[0] for row in events], [row[0] for row in saved])
            self.assertFalse(db.execute("SELECT 1 FROM pending_reminder_edits").fetchone())

    def test_journal_retry_uses_only_latest_confirmed_visible_text(self):
        deadline = self.capture_journal()
        self.fail_edit_history()
        self.change()
        self.refresh()
        self.change("Bob", "Clara", 503)
        self.preview.return_value["text"] = "Clara <A> & &lt;"
        self.refresh()
        with self.r._connection(notify=False) as db:
            pending = db.execute("SELECT body FROM pending_reminder_edits").fetchall()
            self.assertEqual([row[0] for row in pending], ["Clara <A> & &lt;"])
            db.execute("DROP TRIGGER fail_edit_history")
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        with self.r._connection(notify=False) as db:
            row = db.execute("SELECT body,body_until FROM reminder_journal").fetchone()
            self.assertEqual(tuple(row), ("Clara <A> & &lt;", deadline))
            self.assertEqual(db.execute(
                "SELECT count(*) FROM reminder_journal_events WHERE status='edited'"
            ).fetchone()[0], 1)

    def test_expired_pending_journal_edit_cannot_restore_or_extend_the_body(self):
        self.capture_journal()
        self.capture_journal(322)
        self.fail_edit_history()
        self.change()
        self.refresh()
        with self.r._connection(notify=False) as db:
            db.execute("DROP TRIGGER fail_edit_history")
            db.execute("UPDATE reminder_journal SET body_until='2001-01-01T00:00:00+00:00' WHERE message_id='321'")
            db.execute("UPDATE reminder_journal SET body_until='2002-01-01T00:00:00+00:00' WHERE message_id='322'")
        reminder_journal.prune_bodies(self.r, datetime(2001, 2, 1, tzinfo=timezone.utc))
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pending_reminder_edits").fetchone()[0], 1)
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        with self.r._connection(notify=False) as db:
            self.assertFalse(db.execute("SELECT 1 FROM pending_reminder_edits").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM reminder_journal_events WHERE status='edited'").fetchone())
            rows = db.execute("SELECT body FROM reminder_journal ORDER BY message_id").fetchall()
            self.assertEqual([row[0] for row in rows], [None, "Original"])

    def test_fallback_body_survives_expired_edit_target_and_history_failure(self):
        self.capture_journal()
        self.fail_edit_history()
        self.change()
        with patch.object(reminder_edits, "_queue_journal_edit", side_effect=sqlite3.OperationalError()):
            self.refresh()
        with self.r._connection(notify=False) as db:
            db.execute("DELETE FROM reminder_edit_targets")
            db.execute("DROP TRIGGER fail_edit_history")
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Updated")
            self.assertEqual(db.execute("SELECT count(*) FROM reminder_journal_events WHERE status='edited'").fetchone()[0], 1)

    def test_unavailable_retry_marker_does_not_repeat_confirmed_edit(self):
        self.capture_journal()
        self.change()
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE reminder_journal SET body=NULL,body_until='2001-01-01T00:00:00+00:00'")
            db.execute("""CREATE TRIGGER fail_target BEFORE UPDATE ON reminder_edit_targets
                          BEGIN SELECT RAISE(ROLLBACK, 'busy'); END""")
        self.refresh()
        self.assertIsNone(self.r.pending_telegram_edits[(-111, 321)][0])
        with self.r._connection(notify=False) as db:
            db.execute("DROP TRIGGER fail_target")
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertFalse(self.r.pending_telegram_edits)

    def test_double_failure_recovers_even_if_edit_target_expired_before_backoff(self):
        self.capture_journal()
        self.change()
        with patch.object(reminder_edits, "_queue_journal_edit", side_effect=sqlite3.OperationalError()), \
                patch.object(reminder_edits, "_save_edit_without_queue", side_effect=sqlite3.OperationalError()):
            self.refresh()
            self.assertIn((-111, 321), self.r.pending_telegram_edits)
            with self.r._connection(notify=False) as db:
                db.execute("UPDATE reminder_edit_targets SET retry_after=''")
            self.refresh()
            self.bot.edit_message_text.assert_awaited_once()
        with self.r._connection(notify=False) as db:
            db.execute("DELETE FROM reminder_edit_targets")
        with patch.object(reminder_edits, "_queue_journal_edit", side_effect=sqlite3.OperationalError()):
            self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertFalse(self.r.pending_telegram_edits)
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Updated")

    def test_expired_edit_text_does_not_discard_new_assignment_sources(self):
        self.capture_journal()
        self.change()
        self.preview.return_value["assignment_state"] = (
            "2026-12-27", self.sent.isoformat(), ((("order", None, False), "approved"),),
        )
        self.preview.return_value["assignment_weeks"] = ["2026-12-27"]
        with patch.object(reminder_edits, "_queue_journal_edit", side_effect=sqlite3.OperationalError()), \
                patch.object(reminder_edits, "_save_edit_without_queue", side_effect=sqlite3.OperationalError()):
            self.refresh()
        reminder_edits._flush_confirmed_edits(self.r, datetime.now(timezone.utc) + timedelta(days=8), self.logger)
        with self.r._connection(notify=False) as db:
            self.assertIn("2026-12-27", db.execute("SELECT assignment_weeks FROM reminder_edit_targets").fetchone()[0])
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Original")
            db.execute("UPDATE service_replacements SET service_id='order', "
                       "event_date='2026-12-27', source_sunday='2026-12-27', revision=revision+1")
        self.refresh()
        self.bot.edit_message_text.assert_awaited()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)

    def test_deferred_body_survives_target_cleanup_after_restart(self):
        self.capture_journal(321)
        self.capture_journal(322)
        self.fail_edit_history()
        with self.r._connection(notify=False) as db:
            db.execute("""CREATE TRIGGER fail_body BEFORE UPDATE OF body ON reminder_journal
                          BEGIN SELECT RAISE(ROLLBACK, 'PRIVATE'); END""")
            db.execute("""CREATE TRIGGER fail_queue BEFORE INSERT ON pending_reminder_edits
                          BEGIN SELECT RAISE(ROLLBACK, 'PRIVATE'); END""")
        self.change()
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.r = ServiceRegistry(self.r.path)
        self.r.initialize(1001, -101)
        with self.r._connection(notify=False) as db:
            db.execute("DROP TRIGGER fail_queue")
            db.execute("DROP TRIGGER fail_body")
            db.execute("DROP TRIGGER fail_edit_history")
            db.execute("DELETE FROM reminder_edit_targets")
            db.execute("UPDATE reminder_journal SET body=NULL,body_until='2001-01-01' WHERE message_id='322'")
        self.bot.edit_message_text.side_effect = TelegramBadRequest(method=None, message="message is not modified")
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        with self.r._connection(notify=False) as db:
            self.assertEqual(dict(db.execute("SELECT message_id,body FROM reminder_journal")),
                             {"321": "Updated", "322": None})
            self.assertFalse(db.execute("SELECT 1 FROM reminder_journal WHERE edit_body_due IS NOT NULL").fetchone())
        self.assertNotIn("PRIVATE", str(self.logger.mock_calls))

    def test_rollback_of_pending_queue_does_not_undo_confirmed_revision(self):
        self.capture_journal()
        self.fail_edit_history()
        self.change()
        self.refresh()
        with self.r._connection(notify=False) as db:
            db.execute("DROP TRIGGER fail_edit_history")
            db.execute("""CREATE TRIGGER fail_pending BEFORE INSERT ON pending_reminder_edits
                          BEGIN SELECT RAISE(ROLLBACK, 'PRIVATE'); END""")
        self.change("Bob", "Clara", 503)
        self.preview.return_value["text"] = "Clara"
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertNotIn("PRIVATE", str(self.logger.mock_calls))
        with self.r._connection(notify=False) as db:
            self.assertGreater(db.execute("SELECT checked_revision FROM reminder_edit_targets").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT body FROM reminder_journal").fetchone()[0], "Clara")

    def test_oversized_update_replaces_stale_list_once_and_allows_next_edit(self):
        self.capture()
        self.change()
        self.preview.return_value["text"] = "Bob " + "🙂" * 2048
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 321)
        self.assertIn("20.12.2026", edit["text"])
        self.assertIn("не помещается", edit["text"])
        self.assertNotIn("Bob", edit["text"])
        self.change("Bob", "Clara", 503)
        self.preview.return_value["text"] = "Clara"
        self.refresh()
        self.assertIn("Clara", self.bot.edit_message_text.await_args.kwargs["text"])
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

    def test_closed_topic_keeps_configured_route_and_rejects_later_move(self):
        self.r.set_group_thread(1001, "sound", -111, 12)
        route = reminder_edits.delivery_route(self.r, self.r.get_service("sound"))
        refs = []
        reminder_edits.capture(refs, route, MagicMock(message_id=321), -111, None)
        self.change()
        reminder_edits.remember(
            self.r, route, self.rule, refs, self.day, None, self.sent,
            None, datetime.now(timezone.utc), self.logger,
        )
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.r.set_group_thread(1001, "sound", -111, 13)
        self.change("Bob", "Clara", 503)
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()

    def test_clock_rollback_and_concurrent_replacement(self):
        self.capture()
        self.change()
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE service_replacements SET created_at='2001-01-01T00:00:00+00:00'")

        async def edit(**kwargs):
            self.change("Bob", "Clara", 503)
        self.bot.edit_message_text.side_effect = edit
        self.refresh()
        self.bot.edit_message_text.side_effect = None
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)

    def test_chain_order_is_independent_of_wall_clock(self):
        self.change()
        self.change("Bob", "Clara", 503)
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE service_replacements SET created_at='2001-01-01T00:00:00+00:00' "
                       "WHERE old_name='Bob'")
        rows = self.r.list_replacements("sound", self.day.isoformat())
        self.assertEqual([row["new_name"] for row in rows], ["Bob", "Clara"])

    def test_previous_revision_not_replayed_for_new_message(self):
        self.change()
        self.capture()
        self.refresh()
        self.preview.assert_not_called()

    def test_existing_targets_survive_revision_migration(self):
        self.capture()
        self.change()
        with self.r._connection(notify=False) as db:
            db.execute("ALTER TABLE reminder_edit_targets DROP COLUMN checked_revision")
            db.execute("ALTER TABLE service_replacements DROP COLUMN revision")
        self.r.initialize(1001, -101)
        self.refresh()
        self.r.initialize(1001, -101)
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()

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

    async def saved_preview(self, rule, occurrence, *, saved_weeks=None):
        return await app.get_group_reminder_preview(
            rule, MagicMock(admin_tg_id=1001, yandex_public_url=""),
            self.r.path.parent, timezone.utc, self.r, self.logger,
            saved_occurrence=occurrence, saved_weeks=saved_weeks,
        )

    def prepare_approved_reminder(self):
        slots = {self.day.isoformat(): {"звук": ["Alice"]}}
        self.r.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.r, "sound"), slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.capture()
        self.change()
        self.preview = self.saved_preview
        return slots

    def test_reapproved_task_without_assignee_withdraws_only_the_original_message(self):
        rule_id = self.r.add_group_reminder(1001, "sound", 1, "12:00", task="звук")
        self.rule = self.r.get_group_reminder(rule_id)
        self.prepare_approved_reminder()
        self.refresh()
        self.assertIn("Bob", self.bot.edit_message_text.await_args.kwargs["text"])
        self.bot.edit_message_text.reset_mock()
        self.r.approve_schedule_plan(
            1001, "sound", "2026-12", {self.day.isoformat(): {"сборка": ["Clara"]}},
            chat_id=None, message_id=None,
        )
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual((edit["chat_id"], edit["message_id"]), (-111, 321))
        self.assertIn("20.12.2026", edit["text"])
        self.assertIn("больше не действует", edit["text"])
        self.assertNotIn("Clara", edit["text"])
        self.bot.send_message.assert_not_called()
        with self.r._connection(notify=False) as db:
            target = db.execute("SELECT * FROM reminder_edit_targets").fetchone()
            self.assertGreater(target["checked_revision"], 0)
            self.assertEqual(target["retry_after"], "")

    def test_reapproved_empty_day_retries_withdrawal_until_telegram_confirms(self):
        self.prepare_approved_reminder()
        self.r.approve_schedule_plan(
            1001, "sound", "2026-12", {}, chat_id=None, message_id=None,
        )
        self.bot.edit_message_text.side_effect = [
            TimeoutError(), TelegramBadRequest(method=None, message="message is not modified"),
        ]
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        with self.r._connection(notify=False) as db:
            target = db.execute("SELECT * FROM reminder_edit_targets").fetchone()
            self.assertTrue(target["retry_after"])
            db.execute("UPDATE reminder_edit_targets SET retry_after=''")
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        with self.r._connection(notify=False) as db:
            target = db.execute("SELECT * FROM reminder_edit_targets").fetchone()
            self.assertGreater(target["checked_revision"], 0)
            self.assertEqual(target["retry_after"], "")

    def test_restore_after_completed_withdrawal_and_stop_at_expiry(self):
        slots = self.prepare_approved_reminder()
        self.r.approve_schedule_plan(1001, "sound", "2026-12", {}, chat_id=None, message_id=None)
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertIn("больше не действует", self.bot.edit_message_text.await_args.kwargs["text"])
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 321)
        self.assertIn("Alice", edit["text"])
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE reminder_edit_targets SET expires_at='2000-01-01'")
        self.change()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.bot.send_message.assert_not_called()

    def test_restore_during_withdrawal_updates_same_message_again(self):
        slots = self.prepare_approved_reminder()
        self.r.approve_schedule_plan(1001, "sound", "2026-12", {}, chat_id=None, message_id=None)

        async def restore(**kwargs):
            self.assertIn("больше не действует", kwargs["text"])
            self.r.approve_schedule_plan(
                1001, "sound", "2026-12", slots, chat_id=None, message_id=None,
            )

        self.bot.edit_message_text.side_effect = restore
        self.refresh()
        self.bot.edit_message_text.side_effect = None
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 321)
        self.assertIn("Alice", edit["text"])
        self.bot.send_message.assert_not_called()

    def prepare_saved_range(self):
        slots = {self.day.isoformat(): {"звук": ["Alice"]}}
        self.r.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(slots),
            tasks=[{"name": "звук", "window": [-4, 0]}], slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.assertIsNotNone(schedule_plan.approved_range_week(self.r, "sound", self.day))
        reminder_edits.remember(
            self.r, reminder_edits.delivery_route(self.r, self.service), self.rule,
            [(-111, 321)], self.day, self.day, self.sent, None, datetime.now(timezone.utc), self.logger,
        )
        self.change()
        self.preview = self.saved_preview

    def test_saved_range_retries_without_approval_then_uses_ordinary_sunday(self):
        self.prepare_saved_range()
        self.r.cancel_schedule_approval("sound", "2026-12")
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            self.assertTrue(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0])
            db.execute("UPDATE reminder_edit_targets SET retry_after=''")
        self.r.import_excel_plan(
            1001, "sound", "2026-12", dates=[self.day.isoformat()],
            tasks=schedule_plan.plan_tasks(self.r, "sound"),
            slots={self.day.isoformat(): {"звук": ["Clara"]}}, days={},
        )
        self.assertIsNone(schedule_plan.approved_range_week(self.r, "sound", self.day))
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 321)
        self.assertIn("20.12.2026", edit["text"])
        self.assertIn("Clara", edit["text"])
        self.assertNotIn("Bob", edit["text"])
        self.r.approve_schedule_plan(
            1001, "sound", "2026-12", {self.day.isoformat(): {}}, chat_id=None, message_id=None,
        )
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertIn("больше не действует", self.bot.edit_message_text.await_args.kwargs["text"])
        self.bot.send_message.assert_not_called()

    def test_saved_range_withdrawn_when_approved_sunday_disappears(self):
        self.prepare_saved_range()
        self.r.approve_schedule_plan(1001, "sound", "2026-12", {}, chat_id=None, message_id=None)
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["message_id"], 321)
        self.assertIn("20.12.2026", edit["text"])
        self.assertIn("больше не действует", edit["text"])
        self.bot.send_message.assert_not_called()

    def test_missing_approval_does_not_withdraw_message(self):
        self.capture()
        self.change()
        self.preview = self.saved_preview
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            target = db.execute("SELECT * FROM reminder_edit_targets").fetchone()
            self.assertTrue(target["retry_after"])
            self.assertEqual(target["checked_revision"], 0)

    def test_preview_error_with_approved_plan_retries_original_update(self):
        self.prepare_approved_reminder()
        with patch.object(app, "_load_service_task_assignments", side_effect=OSError()):
            self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE reminder_edit_targets SET retry_after=''")
        self.refresh()
        self.assertIn("Bob", self.bot.edit_message_text.await_args.kwargs["text"])

    def test_render_approved_date_after_replacement_instead_of_next_occurrence(self):
        slots = self.prepare_approved_reminder()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Bob", text)
        self.assertNotIn("Alice", text)
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Alice", text)
        self.assertNotIn("Bob", text)

    def test_reapproval_without_replacement_edits_existing_message_once(self):
        slots = {self.day.isoformat(): {"звук": ["Alice"]}}
        self.r.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.r, "sound"), slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.capture()
        self.preview = self.saved_preview
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        slots[self.day.isoformat()]["звук"] = ["Clara"]
        self.r.approve_schedule_plan(1001, "sound", "2026-12", slots, chat_id=None, message_id=None)
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertIn("Clara", self.bot.edit_message_text.await_args.kwargs["text"])
        self.assertFalse(self.r.list_replacements("sound", self.day.isoformat()))

    def test_updated_source_week_is_used_for_future_replacements(self):
        self.capture()
        self.change()
        self.preview.return_value["assignment_state"] = (
            "2026-12-27", self.sent.isoformat(), ((("order", None, False), "approved"),),
        )
        self.refresh()
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE service_replacements SET service_id='order', "
                       "event_date='2026-12-27', source_sunday='2026-12-27', revision=revision+1")
        self.refresh()
        self.refresh()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)

    def test_import_rechecks_message_sent_after_replacement(self):
        slots = {self.day.isoformat(): {"звук": ["Alice"]}}
        self.change()
        self.capture()
        self.refresh()
        self.preview.assert_not_called()
        self.r.import_excel_plan(
            1001, "sound", "2026-12", dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.r, "sound"), slots=slots, days={},
        )
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()

    def prepare_shifted_task(self, sunday, *, legacy=False, direct=False):
        self.day = sunday - timedelta(days=4)
        self.sent = self.day - timedelta(days=1)
        rule_id = self.r.add_group_reminder(1001, "sound", 1, "12:00", task="звук")
        self.rule = self.r.get_group_reminder(rule_id)
        month = sunday.strftime("%Y-%m")
        slots = {sunday.isoformat(): {"звук": ["Alice"]}}
        self.r.save_schedule_draft(
            "sound", month, run_id=None, dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.r, "sound"), slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(
            1001, "sound", month, slots, chat_id=None, message_id=None,
            approved_slot_days={sunday.isoformat(): {"звук": {"Alice": -4}}},
        )
        self.preview = self.saved_preview
        if direct:
            reminder_edits.remember(
                self.r, reminder_edits.delivery_route(self.r, self.service), self.rule,
                [(-111, 321)], self.day, None, self.sent, None, datetime.now(timezone.utc),
                self.logger, assignment_weeks=[sunday.isoformat()],
            )
        else:
            self.capture()
            self.change()
            self.refresh()
            self.assertIn("Bob", self.bot.edit_message_text.await_args.kwargs["text"])
            self.bot.edit_message_text.reset_mock()
        if legacy:
            with self.r._connection(notify=False) as db:
                db.execute("UPDATE service_replacements SET source_sunday=NULL")
                db.execute("UPDATE reminder_edit_targets SET assignment_weeks=NULL")
        self.r.approve_schedule_plan(1001, "sound", month, {}, chat_id=None, message_id=None)

    def test_removed_weekday_without_replacement_uses_saved_weeks(self):
        self.prepare_shifted_task(date(2026, 12, 20), direct=True)
        self.assertFalse(self.r.list_replacements("sound", self.day.isoformat()))
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("16.12.2026", text)
        self.assertIn("больше не действует", text)

    def test_other_month_after_withdrawal_does_not_restart_retry_loop(self):
        self.prepare_shifted_task(date(2026, 11, 1), direct=True)
        self.refresh()
        self.r.import_excel_plan(
            1001, "sound", "2026-10", dates=["2026-10-25"],
            tasks=schedule_plan.plan_tasks(self.r, "sound"),
            slots={"2026-10-25": {"сборка": ["Clara"]}}, days={},
        )
        self.refresh()
        with self.r._connection(notify=False) as db:
            self.assertEqual(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0], "")

    def test_removed_weekday_belongs_to_reapproved_sunday_across_months(self):
        self.prepare_shifted_task(date(2026, 11, 1))
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("28.10.2026", text)
        self.assertIn("больше не действует", text)

    def test_removed_weekday_without_known_sunday_in_one_month(self):
        self.prepare_shifted_task(date(2026, 12, 20), legacy=True)
        self.refresh()
        self.assertIn("больше не действует", self.bot.edit_message_text.await_args.kwargs["text"])

    def test_removed_weekday_with_ambiguous_legacy_month_keeps_target(self):
        self.prepare_shifted_task(date(2026, 11, 1), legacy=True)
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            self.assertTrue(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0])

    def test_neighbour_month_does_not_confirm_removed_weekday_after_approval_cancelled(self):
        self.prepare_shifted_task(date(2026, 11, 1))
        self.r.cancel_schedule_approval("sound", "2026-11")
        self.r.import_excel_plan(
            1001, "sound", "2026-10", dates=["2026-10-25"],
            tasks=schedule_plan.plan_tasks(self.r, "sound"),
            slots={"2026-10-25": {"сборка": ["Clara"]}}, days={},
            approved_slot_days={"2026-10-25": {"сборка": {"Clara": 3}}},
        )
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            self.assertTrue(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0])

    def test_legacy_recheck_near_month_boundary_needs_new_approval_of_own_month(self):
        # Both possible Sundays are in November, but the October import also
        # queues this legacy replacement for a check within its six-day margin.
        self.day = date(2026, 11, 4)
        self.sent = self.day - timedelta(days=1)
        rule_id = self.r.add_group_reminder(1001, "sound", 1, "12:00", task="звук")
        self.rule = self.r.get_group_reminder(rule_id)
        self.preview = self.saved_preview

        def approve_empty(sunday):
            self.r.import_excel_plan(
                1001, "sound", sunday[:7], dates=[sunday],
                tasks=schedule_plan.plan_tasks(self.r, "sound"), slots={sunday: {}}, days={},
            )

        approve_empty("2026-11-08")
        self.change()
        self.capture()
        approve_empty("2026-10-25")
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            self.assertTrue(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0])
            db.execute("UPDATE reminder_edit_targets SET retry_after=''")
        approve_empty("2026-11-08")
        self.refresh()
        self.assertIn("больше не действует", self.bot.edit_message_text.await_args.kwargs["text"])

    def prepare_overlapping_task_weeks(self, *, both=False):
        sunday = date(2026, 12, 20)
        self.day = date(2026, 12, 16)
        self.sent = self.day - timedelta(days=1)
        rule_id = self.r.add_group_reminder(1001, "sound", 1, "12:00", task="звук")
        if not both:
            self.r.set_group_reminder_period(1001, rule_id, sunday, sunday, today=self.sent)
        self.rule = self.r.get_group_reminder(rule_id)
        self.preview = self.saved_preview
        slots = {"2026-12-13": {"звук": ["Clara"]}, "2026-12-20": {"звук": ["Alice"]}}
        self.r.save_schedule_draft(
            "sound", "2026-12", run_id=None, dates=list(slots),
            tasks=schedule_plan.plan_tasks(self.r, "sound"), slots=slots, last_served={},
        )
        self.r.approve_schedule_plan(
            1001, "sound", "2026-12", slots, chat_id=None, message_id=None,
            approved_slot_days={
                "2026-12-13": {"звук": {"Clara": 3}},
                "2026-12-20": {"звук": {"Alice": -4}},
            },
        )
        self.capture()

    def test_both_source_weeks_removed_without_replacements(self):
        self.prepare_overlapping_task_weeks(both=True)
        result = asyncio.run(self.saved_preview(self.rule["id"], (self.day, self.sent, None)))
        self.assertEqual(result["assignment_weeks"], ["2026-12-13", "2026-12-20"])
        reminder_edits.remember(
            self.r, reminder_edits.delivery_route(self.r, self.service), self.rule,
            [(-111, 322)], self.day, None, self.sent, None, datetime.now(timezone.utc),
            self.logger, assignment_weeks=result["assignment_weeks"],
        )
        self.r.approve_schedule_plan(1001, "sound", "2026-12", {}, chat_id=None, message_id=None)
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 322)

    def remove_in_period_week(self):
        self.r.approve_schedule_plan(
            1001, "sound", "2026-12", {"2026-12-13": {"звук": ["Clara"]}},
            chat_id=None, message_id=None, approved_slot_days={"2026-12-13": {"звук": {"Clara": 3}}},
        )

    def test_out_of_period_assignment_and_replacement_do_not_block_withdrawal(self):
        self.prepare_overlapping_task_weeks()
        self.change()
        self.refresh()
        self.assertIn("Bob", self.bot.edit_message_text.await_args.kwargs["text"])
        self.bot.edit_message_text.reset_mock()
        self.remove_in_period_week()
        self.change("Clara", "Alice", 501)
        self.refresh()
        self.refresh()
        self.bot.edit_message_text.assert_awaited_once()
        text = self.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("16.12.2026", text)
        self.assertIn("больше не действует", text)
        self.assertNotIn("Clara", text)

    def test_out_of_period_reapproval_alone_does_not_confirm_withdrawal(self):
        self.prepare_overlapping_task_weeks()
        self.change("Clara", "Bob", 502)
        self.remove_in_period_week()
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            self.assertTrue(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0])

    def test_legacy_replacement_cannot_confirm_which_week_is_in_period(self):
        self.prepare_overlapping_task_weeks()
        self.change("Clara", "Bob", 502)
        with self.r._connection(notify=False) as db:
            db.execute("UPDATE service_replacements SET source_sunday=NULL")
        self.remove_in_period_week()
        self.refresh()
        self.bot.edit_message_text.assert_not_called()
        with self.r._connection(notify=False) as db:
            self.assertTrue(db.execute("SELECT retry_after FROM reminder_edit_targets").fetchone()[0])

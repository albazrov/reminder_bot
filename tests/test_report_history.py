import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from bot import app, reminder_journal as journal
from bot.report_server import report
from bot.service_registry import ServiceRegistry


class ReportHistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "registry.sqlite"
        self.registry = ServiceRegistry(self.path)
        self.registry.initialize(1001, -99999)

    def history(self, send_failures, delete_failures=0):
        with self.registry._connection(notify=False) as db:
            ttl = 1 if delete_failures else None
            delivery = journal.enqueue(db, "sound", 1, None, "max", "manual", ttl)
            for _ in range(send_failures):
                journal.failed(db, delivery, "http_429", retry=True)
            journal.sent(db, delivery, -99999, "mid")
            for _ in range(delete_failures):
                journal.deletion(db, delivery, "delete_retry", reason="http_429")
            if delete_failures:
                journal.deletion(db, delivery, "deleted")
        return self.report_events()

    def report_events(self):
        card, = report(self.path, {}, timezone.utc)["cards"]
        row, = card["deliveries"]
        return [(event["status"], event["retry"]) for event in reversed(row["events"])]

    def repair_after_deletion(self, delay, retries):
        with self.registry._connection(notify=False) as db:
            delivery = journal.enqueue(db, "sound", 1, None, "telegram", "manual", 1)
            queued = db.execute("SELECT queued_at FROM reminder_journal WHERE id=?", (delivery,)).fetchone()[0]
            sent_at = datetime.fromisoformat(queued)
            journal._accept(db, delivery, -99999, 78, sent_at)
            for _ in range(retries):
                journal.deletion(db, delivery, "delete_retry", reason="rate_limit", now=sent_at + delay)
            journal.deletion(db, delivery, "deleted", now=sent_at + delay)
        journal.reconcile_telegram(self.registry)
        return self.report_events()

    def test_service_filter_matches_catalog_without_losing_archived_history(self):
        self.history(0)
        with self.registry._connection(notify=False) as db:
            db.execute("UPDATE services SET enabled=0")
            db.execute("UPDATE services SET archived=1 WHERE id='sound'")
        result = report(self.path, {}, timezone.utc)
        ids = {item["id"] for item in result["services"]}
        self.assertTrue(ids)
        self.assertNotIn("sound", ids)
        self.assertEqual(ids, {item["id"] for item in self.registry.list_services()})
        self.assertEqual(result["total"], 1)

    def test_cancelled_inflight_post_precedes_max_acceptance(self):
        with self.registry._connection(notify=False) as db:
            delivery = journal.enqueue(db, "sound", 1, None, "max", "manual", 1)
            journal.failed(db, delivery, "http_429", retry=True)
            journal.failed(db, delivery, "queue_cancelled")
            journal.sent(db, delivery, -99999, "mid")
        self.assertEqual(self.report_events(), [
            ("queued", None), ("send_retry", 0), ("send_failed", 1),
            ("sent", 1), ("delete_pending", None),
        ])

    def test_one_failed_history_write_does_not_block_other_expirations(self):
        now = datetime.now(timezone.utc)
        bot = MagicMock()
        bot.delete_message = AsyncMock(return_value=True)
        self.registry.max_client = AsyncMock()
        self.registry.max_client.delete_message.return_value = True
        with self.registry._connection(notify=False) as db:
            for channel, mid in (("telegram", 10), ("telegram", 11), ("max", "a"), ("max", "b")):
                delivery = journal.enqueue(db, "sound", 1, now.date().isoformat(), channel, "manual", 1)
                journal.sent(db, delivery, -99999, mid, now)
            db.execute("""CREATE TRIGGER broken_history BEFORE INSERT ON reminder_journal_events
                WHEN NEW.status='deleted' AND (SELECT message_id FROM reminder_journal
                    WHERE id=NEW.delivery_id) IN ('10','a')
                BEGIN SELECT RAISE(ROLLBACK,'history unavailable'); END""")
        asyncio.run(app._expire_group_reminder_messages(
            bot, self.registry, 1001, now + timedelta(hours=2), MagicMock(),
        ))
        self.assertEqual(bot.delete_message.await_count, 2)
        self.assertEqual(self.registry.max_client.delete_message.await_count, 2)
        with self.registry._connection(notify=False) as db:
            self.assertEqual(dict(db.execute("SELECT message_id,status FROM reminder_journal")), {
                "10": "delete_pending", "11": "deleted", "a": "delete_pending", "b": "deleted",
            })

    def test_delayed_capture_only_schedules_parts_not_already_deleted(self):
        now = datetime.now(timezone.utc)
        day = now.date().isoformat()
        refs = ((-99999, 10), (-99999, 11))
        with self.registry._connection(notify=False) as db:
            delivery = journal.enqueue(db, "sound", 1, day, "telegram", "manual", 1)
            journal.sent(db, delivery, -99999, 10, now)
        self.registry.capture_group_reminder_messages("sound", 1, day, refs, 1, sent_at=now)
        later = now + timedelta(hours=2)
        first, = self.registry.list_due_group_reminder_messages(later)
        self.registry.complete_group_reminder_message_deletion(first["id"])
        self.registry.record_group_reminder_messages("sound", 1, day, refs, 1, sent_at=now)
        second, = self.registry.list_due_group_reminder_messages(later)
        self.assertEqual(second["message_id"], 11)
        self.assertFalse(self.registry.list_group_reminder_expiry_captures())

    def test_receipt_repaired_after_deletion_uses_event_time(self):
        self.assertEqual(self.repair_after_deletion(timedelta(hours=1), 0), [
            ("queued", None), ("sent", 0), ("delete_pending", None), ("deleted", 0),
        ])

    def test_repaired_receipt_precedes_deletion_in_same_second(self):
        self.assertEqual(self.repair_after_deletion(timedelta(), 1), [
            ("queued", None), ("sent", 0), ("delete_pending", None),
            ("delete_retry", 0), ("deleted", 1),
        ])

    def test_late_receipt_does_not_displace_recent_retries(self):
        events = self.repair_after_deletion(timedelta(hours=1), 101)
        self.assertEqual(len(events), 101)
        self.assertEqual(events[:2], [("queued", None), ("delete_retry", 2)])
        self.assertEqual(events[-2:], [("delete_retry", 100), ("deleted", 101)])

    def test_send_retry_ordinals_survive_truncation(self):
        events = self.history(101)
        self.assertEqual(len(events), 101)
        self.assertEqual(events[:2], [("queued", None), ("send_retry", 2)])
        self.assertEqual(events[-2:], [("send_retry", 100), ("sent", 101)])

    def test_delete_retry_ordinals_survive_truncation_independently_of_send(self):
        events = self.history(3, 104)
        self.assertEqual(len(events), 101)
        self.assertEqual(events[:2], [("queued", None), ("delete_retry", 5)])
        self.assertEqual(events[-2:], [("delete_retry", 103), ("deleted", 104)])

    def test_first_attempt_of_each_operation_is_not_a_retry(self):
        self.assertEqual(self.history(1, 2), [
            ("queued", None), ("send_retry", 0), ("sent", 1), ("delete_pending", None),
            ("delete_retry", 0), ("delete_retry", 1), ("deleted", 2),
        ])

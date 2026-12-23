import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bot import reminder_journal as journal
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

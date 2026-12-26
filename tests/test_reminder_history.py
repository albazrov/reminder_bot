import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot import reminder_journal as journal
from bot.reminder_history import legacy_receipts
from bot.service_registry import ServiceRegistry


DAY = "2026-12-27"
TELEGRAM = "2026-12-23T16:00:00.123456+00:00"
MAX = "2026-12-23T19:00:01+03:00"
IMPORTED = "2026-12-24T11:00:00+00:00"


class LegacyReceiptsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        registry = ServiceRegistry(Path(tmp.name) / "registry.sqlite")
        registry.initialize(1001, -99999)
        self.rule = registry.add_group_reminder(1001, "sound", 4, "19:00", allow_duplicate=True)
        self.db = sqlite3.connect(registry.path)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.delivery = self.import_message(15)

    def import_message(self, message):
        delivery = journal.attach_telegram(self.db, dict(
            service_id="sound", reminder_id=self.rule, event_date=DAY, chat_id=-99999,
            message_id=message, delete_at="2026-12-24T16:00:00+00:00",
            attempts=0, next_attempt_at=None, failed_at=None,
        ))
        self.db.execute("UPDATE reminder_journal_events SET at=? WHERE delivery_id=?", (IMPORTED, delivery))
        return delivery

    def mark(self, key, at, day=DAY):
        self.db.execute("INSERT INTO group_reminder_deliveries VALUES(?,?,?,?)", (self.rule, day, key, at))

    def test_read_only_marks_survive_deletion_and_ignore_other_dates_and_admin_alerts(self):
        self.mark("group:-99999", TELEGRAM)
        self.mark("max:-9001", MAX)
        self.mark("max:-9002", MAX, "2026-12-20")
        self.mark("admin:empty-group-text", TELEGRAM)
        journal.enqueue(self.db, "sound", self.rule, "2026-12-20", "telegram", "manual", None)
        journal.deletion(self.db, self.delivery, "deleted")
        self.db.execute("PRAGMA query_only=ON")
        self.assertEqual(legacy_receipts(self.db, self.delivery), {"telegram": TELEGRAM, "max": MAX})
        self.assertIsNone(self.db.execute("SELECT sent_at FROM reminder_journal WHERE id=?",
                                          (self.delivery,)).fetchone()[0])

    def test_single_max_mark_does_not_require_a_telegram_mark(self):
        self.mark("max:-9001", MAX)
        self.assertEqual(legacy_receipts(self.db, self.delivery), {"max": MAX})
        self.mark("max:-9002", MAX)
        self.assertEqual(legacy_receipts(self.db, self.delivery), {})
        self.mark("group:-99999", TELEGRAM)
        self.assertEqual(legacy_receipts(self.db, self.delivery), {"telegram": TELEGRAM})

    def test_no_match_to_another_telegram_chat_or_service(self):
        self.mark("group:-99998", TELEGRAM)
        self.mark("max:-9001", MAX)
        self.assertEqual(legacy_receipts(self.db, self.delivery), {})
        self.mark("group:-99999", TELEGRAM)
        self.assertEqual(legacy_receipts(self.db, self.delivery), {})
        self.db.execute("DELETE FROM group_reminder_deliveries WHERE recipient_key='group:-99998'")
        self.db.execute("UPDATE reminder_journal SET service_id='kitchen'")
        self.assertEqual(legacy_receipts(self.db, self.delivery), {})

    def test_no_match_for_repeated_legacy_messages(self):
        self.mark("group:-99999", TELEGRAM)
        self.mark("max:-9001", MAX)
        other = self.import_message(16)
        for delivery in (self.delivery, other):
            self.assertEqual(legacy_receipts(self.db, delivery), {})

    def test_no_match_for_manual_or_new_dispatch_even_before_it_has_a_chat_id(self):
        self.mark("group:-99999", TELEGRAM)
        self.mark("max:-9001", MAX)
        for channel, source in (("telegram", "manual"), ("telegram", "auto"), ("max", "auto")):
            with self.subTest(channel=channel, source=source):
                other = journal.enqueue(self.db, "sound", self.rule, DAY, channel, source, None)
                self.assertEqual(legacy_receipts(self.db, self.delivery), {})
                self.assertEqual(legacy_receipts(self.db, other), {})
                self.db.execute("DELETE FROM reminder_journal WHERE id=?", (other,))

    def test_ignore_replaced_marks_invalid_times_and_invalid_recipients(self):
        for key, at in (
            ("group:-99999", "2026-12-24T15:00:00+00:00"),
            ("group:-99999", "2026-12-21T16:00:00+00:00"),
            ("max:-9001", "2026-12-24T14:00:01+03:00"),
            ("max:-9001", "2026-12-23T19:00:00"),
            ("max:-9001", "invalid"),
            ("max:admin", MAX),
            ("max:0", MAX),
            ("max:9223372036854775808", MAX),
        ):
            with self.subTest(key=key, at=at):
                self.db.execute("DELETE FROM group_reminder_deliveries")
                self.mark(key, at)
                self.assertEqual(legacy_receipts(self.db, self.delivery), {})

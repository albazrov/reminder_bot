import json
import logging
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from bot import identity_catalog, identity_delivery, identity_sync, reminder_journal
from bot.service_registry import ServiceRegistry


class IdentityDeliveryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.db = self.registry._connect()
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA trusted_schema=OFF")
        self.db.execute("BEGIN IMMEDIATE")
        identity_catalog.create_catalog(self.db)

    def prepare(self):
        identity_catalog.backfill_catalog(self.db)
        identity_sync.prepare(self.db)

    def plan(self, people=None):
        slots = json.dumps({"2027-01-03": {"звук": people or ["А"]}, "2027-01-10": {"звук": ["Б"]}})
        tasks = json.dumps([{"name": "звук", "day": -3}])
        self.db.execute("""
            INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,
              approved_tasks_json,approved_at,updated_at)
            VALUES('sound','2027-01','["2027-01-03","2027-01-10"]',?,?,?,?,
                   '2026-12-01T10:00:00+00:00','2026-12-01T10:00:00+00:00')
        """, (tasks, slots, slots, tasks))

    def replacement(self, old, new, revision, *, second=False, account=None):
        day, sunday = ("2027-01-07", "2027-01-10") if second else ("2026-12-31", "2027-01-03")
        self.db.execute("""
            INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,telegram_id,
                source,created_by,created_at,source_sunday,revision)
            VALUES('sound',?,'звук',?,?,?,'admin',1001,'2026-12-02T10:00:00+00:00',?,?)
        """, (day, old, new, account, sunday, revision))

    def verify(self):
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        before = self.db.total_changes
        self.assertEqual(identity_delivery.discrepancies(self.db), [])
        operation = self.db.execute("SELECT operation_id FROM identity_operations LIMIT 1").fetchone()[0]
        identity_delivery.sync(self.db, operation, baseline=True)
        self.assertEqual(self.db.total_changes, before)

    def test_swap_uses_one_operation_and_preserves_original_week_and_assignment(self):
        self.plan()
        self.prepare()
        self.replacement("А", "Б", 1)
        self.replacement("Б", "А", 2, second=True)
        identity_sync.sync(self.db, actor=1001)
        rows = list(self.db.execute("""
            SELECT r.operation_id,r.event_date,r.source_sunday,r.old_user_id,a.user_id,a.sunday,a.starts_on
            FROM replacements r JOIN assignments a USING(assignment_id) ORDER BY revision
        """))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["operation_id"], rows[1]["operation_id"])
        self.assertEqual(rows[0]["source_sunday"], "2027-01-03")
        for row in rows:
            self.assertEqual(row["old_user_id"], row["user_id"])
            self.assertEqual(row["event_date"], row["starts_on"])
            self.assertEqual(row["source_sunday"], row["sunday"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE replacements SET service_id='kitchen'")
        self.verify()

    def test_reverse_and_archive_keep_first_event_and_do_not_reassign_old_account(self):
        self.plan()
        self.db.execute("INSERT INTO service_members(service_id,name,telegram_id,source,updated_at) "
                        "VALUES ('sound','Б',2042,'manual','2026-12-21')")
        self.replacement("А", "Б", 1, account=2042)
        identity_catalog.backfill_catalog(self.db)
        self.db.execute("UPDATE user_accounts SET valid_from='2026-12-21' WHERE external_id='2042'")
        self.prepare()
        first = self.db.execute("SELECT * FROM replacements").fetchone()
        owner = self.db.execute("SELECT user_id FROM user_accounts WHERE external_id='2042'").fetchone()[0]
        self.assertNotEqual(first["new_user_id"], owner)
        self.assertIn("unverified_substitute", first["review_reason"])
        self.replacement("Б", "А", 2)
        identity_sync.sync(self.db)
        reverse = self.db.execute("SELECT * FROM replacements WHERE revision=2").fetchone()
        self.assertEqual(reverse["assignment_id"], first["assignment_id"])
        self.assertEqual(reverse["old_user_id"], first["new_user_id"])
        self.db.execute("""
            INSERT INTO service_replacement_history
            SELECT service_id,event_date,task,old_name,new_name,telegram_id,username,source,created_by,
                   created_at,source_sunday FROM service_replacements WHERE revision=1
        """)
        self.db.execute("DELETE FROM service_replacements WHERE revision=1")
        self.replacement("А", "В", 3)
        identity_sync.sync(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM replacements").fetchone()[0], 3)
        archived = self.db.execute("SELECT * FROM replacements WHERE historical=1").fetchone()
        self.assertEqual(archived["replacement_id"], first["replacement_id"])
        self.assertEqual(archived["operation_id"], first["operation_id"])
        last = self.db.execute("SELECT * FROM replacements WHERE revision=3").fetchone()
        self.assertEqual(last["assignment_id"], first["assignment_id"])
        self.verify()

    def test_second_half_failure_rolls_back_both_replacements_and_their_operation(self):
        self.plan()
        self.prepare()
        self.db.execute("""
            CREATE TRIGGER reject_second BEFORE INSERT ON replacements WHEN NEW.revision=2
            BEGIN SELECT RAISE(ABORT,'second half'); END
        """)
        self.db.commit()
        count = self.db.execute("SELECT count(*) FROM identity_operations").fetchone()[0]
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second half"):
            with self.db:
                self.replacement("А", "Б", 1)
                self.replacement("Б", "А", 2, second=True)
                identity_sync.sync(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM identity_operations").fetchone()[0], count)
        self.assertIsNone(self.db.execute("SELECT 1 FROM service_replacements").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM replacements").fetchone())
        self.db.execute("BEGIN")
        self.verify()

    def test_duplicate_slots_and_history_are_preserved_for_review(self):
        self.plan(["А", "А"])
        self.replacement("А", "Гость", 1)
        for _ in range(2):
            self.db.execute("""
                INSERT INTO service_replacement_history(service_id,event_date,task,old_name,new_name,
                    username,source,created_at) VALUES('unknown','2025-01-01','звук','А','Б','','admin','2024-12-01')
            """)
        self.prepare()
        rows = list(self.db.execute("SELECT assignment_id,old_user_id,review_reason FROM replacements"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r["old_user_id"] for r in rows}), 3)
        self.assertTrue(all(r["assignment_id"] is None and "unknown_assignment" in r["review_reason"] for r in rows))
        self.verify()

    def test_approval_is_separate_from_channel_publications_and_preserves_both_formats(self):
        self.plan()
        self.prepare()
        self.assertEqual(self.db.execute("SELECT count(*) FROM publications").fetchone()[0], 0)
        secondary = json.dumps({"format": "png", "message_ids": [15], "chat_id": -12})
        self.db.execute("""
            UPDATE schedule_plans SET message_id=12,message_ids_json='[12,14]',chat_id=-12,thread_id=55,
                target_thread_id=56,additional_publication_json=?,telegram_approved_at=approved_at,
                baseline_json=json_object('slots',json(approved_json))
        """, (secondary,))
        self.db.execute("INSERT INTO max_group_chats VALUES('sound',-123,'test')")
        self.db.execute("INSERT INTO max_schedule_publications VALUES('sound','2027-01','v1','{}')")
        identity_sync.sync(self.db)
        rows = self.db.execute("""
            SELECT p.channel,p.chat_id,p.references_json,v.kind FROM publications p
            JOIN plan_versions v USING(version_id) ORDER BY channel
        """).fetchall()
        self.assertEqual([(r["channel"], r["kind"]) for r in rows], [("max", "max"), ("telegram", "telegram")])
        self.assertEqual(rows[0]["chat_id"], -123)
        refs = json.loads(rows[1]["references_json"])
        self.assertEqual(refs["additional_publication_json"], secondary)
        self.assertEqual(refs["message_ids_json"], "[12,14]")
        self.assertEqual((refs["thread_id"], refs["target_thread_id"]), (55, 56))
        self.db.execute("UPDATE schedule_plans SET message_id=20,message_ids_json='[20]'")
        identity_sync.sync(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM publications WHERE retired_by IS NOT NULL").fetchone()[0], 1)
        self.verify()

    def test_receipt_key_pending_cursor_and_expiry_survive_reapproval_and_redaction(self):
        self.plan()
        self.prepare()
        queued = datetime(2026, 12, 21, tzinfo=timezone.utc)
        args = (self.db, "sound", 42, "2026-12-31", "telegram", "auto", 12)
        delivery = reminder_journal.enqueue(*args, key="part-one", queued_at=queued)
        self.assertEqual(reminder_journal.enqueue(*args, key="part-one"), delivery)
        reminder_journal.set_body(self.db, delivery, "PRIVATE TEXT")
        self.db.execute("INSERT INTO telegram_pending_receipts VALUES (?,-123,72,?)", (delivery, queued.isoformat()))
        identity_sync.sync(self.db)
        row = self.db.execute("SELECT * FROM receipts").fetchone()
        self.assertEqual((row["status"], row["delivery_key"]), ("queued", "part-one"))
        self.assertIsNotNone(row["version_id"])
        self.db.execute("UPDATE schedule_plans SET approved_at='2026-12-23T10:00:00+00:00'")
        identity_sync.sync(self.db)
        reminder_journal.sent(self.db, delivery, -123, 72, queued)
        self.db.execute("DELETE FROM telegram_pending_receipts")
        identity_sync.sync(self.db)
        receipt = self.db.execute("SELECT * FROM receipts").fetchone()
        self.assertEqual(receipt["version_id"], row["version_id"])
        self.assertEqual((receipt["message_id"], receipt["delete_at"]), ("72", "2026-12-21T12:00:00+00:00"))
        self.assertEqual(receipt["status"], "delete_pending")
        for table in identity_delivery.TABLES:
            for saved in self.db.execute(f"SELECT * FROM {table}"):
                self.assertNotIn("PRIVATE TEXT", str(tuple(saved)))
        self.verify()

    def test_reconciliation_checks_both_directions_without_disclosing_keys_or_message_text(self):
        self.db.execute("INSERT INTO month_summary_deliveries VALUES(9009,'2027-01','now')")
        self.db.execute("INSERT INTO max_messages(service_id,chat_id,event_key,parts_json,next_part) "
                        """VALUES('sound',-123,'schedule:2027-01:abc','["PRIVATE TEXT"]',1)""")
        self.prepare()
        self.db.execute("UPDATE max_messages SET next_part=2")
        self.db.execute("DELETE FROM month_summary_deliveries")
        self.db.execute("INSERT INTO event_note_deliveries VALUES('2027-01-03','sound','now')")
        before = self.db.total_changes
        differences = identity_delivery.discrepancies(self.db)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual({d["table"] for d in differences},
                         {"max_messages", "month_summary_deliveries", "event_note_deliveries"})
        self.assertNotIn("9009", str(differences))
        self.assertNotIn("PRIVATE TEXT", str(differences))
        identity_sync.sync(self.db)
        self.verify()

    def test_spool_replay_remains_owned_by_journal_and_never_resends(self):
        self.plan()
        self.prepare()
        self.db.commit()
        queued = "2026-12-21T00:00:00+00:00"
        receipt = ("spool-one", "sound", 42, "2026-12-31", "auto", 12, None, None,
                   -123, 80, queued, queued, "PRIVATE TEXT")
        for _ in range(2):
            reminder_journal._defer_send(self.registry, receipt)
            reminder_journal._replay_sends(self.registry, logging.getLogger(__name__))
            self.assertEqual(reminder_journal._replay_sends(self.registry, logging.getLogger(__name__)), {})
        self.db.execute("BEGIN")
        for table in ("reminder_journal", "receipts"):
            rows = list(self.db.execute(f"SELECT delivery_key,message_id,status FROM {table}"))
            self.assertEqual([tuple(r) for r in rows], [("spool-one", "80", "delete_pending")])
        self.verify()

    def test_max_pending_message_is_not_success_and_failed_delivery_keeps_no_mark(self):
        self.prepare()
        delivery = reminder_journal.enqueue(
            self.db, "sound", 42, "2026-12-31", "max", "auto", 12, key="max:auto:batch:0",
        )
        self.db.execute("INSERT INTO max_pending_receipts VALUES (?,-123,'mid.ext','2026-12-22')", (delivery,))
        identity_sync.sync(self.db)
        self.assertEqual(self.db.execute("SELECT status FROM receipts").fetchone()[0], "queued")
        self.assertTrue(self.db.execute(
            "SELECT 1 FROM delivery_markers WHERE source_table='max_pending_receipts'"
        ).fetchone())
        self.db.execute("DELETE FROM max_pending_receipts")
        reminder_journal.event(self.db, delivery, "send_failed", reason="superseded")
        identity_sync.sync(self.db)
        self.assertEqual(tuple(self.db.execute("SELECT status,sent_at,delivery_key FROM receipts").fetchone()),
                         ("send_failed", None, "max:auto:batch:0"))
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM delivery_markers WHERE source_table IN ('max_pending_receipts','group_reminder_deliveries')"
        ).fetchone())
        self.verify()

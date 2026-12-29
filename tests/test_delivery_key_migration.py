"""Offline cutover, including dependencies, delivery receipts and stale bindings."""
import sqlite3
import unittest

from bot import identity_rehearsal
from tests import test_schedule_editor as editor


class DeliveryKeysTest(unittest.TestCase):
    def setUp(self):
        fixture = editor.ScheduleEditorTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.r = fixture.r
        self.fixture = fixture

    def migrate(self):
        return identity_rehearsal.prepare_test_catalog(self.r, revision="a" * 40)

    def test_receipt_sequence_and_idempotent_updates(self):
        text = self.r.upsert_user_text(111, "sound", editor.ROLE, "old")
        with self.r._connection() as db:
            db.execute("INSERT INTO user_reminder_schedules(id,text_id,reminder_days,reminder_time) "
                       "VALUES (9,?,1,'19:00')", (text,))
            db.execute("INSERT INTO user_reminder_deliveries VALUES(9,?,'2026-12-01')", (editor.ONE,))
            db.execute("UPDATE sqlite_sequence SET seq=500 WHERE name='user_reminder_texts'")
            self.r._save_confirmation(db, "sound", editor.ONE, editor.ROLE, 111, "A", "confirmed")
        self.migrate()
        self.assertEqual(self.r.upsert_user_text(111, "sound", editor.ROLE, "new"), text)
        self.assertGreater(self.r.upsert_user_text(112, "sound", editor.ROLE, "next"), 500)
        with self.r._connection() as db:
            self.assertTrue(self.r._save_confirmation(db, "sound", editor.ONE, editor.ROLE, 111, "A", "declined"))
            self.assertFalse(self.r._save_confirmation(db, "sound", editor.ONE, editor.ROLE, 111, "A", "declined"))
        self.r.initialize(editor.ADMIN, -10001)
        self.migrate()
        with self.r._connection() as db:
            self.assertEqual(tuple(db.execute(
                "SELECT t.id,t.body,d.event_date,c.status FROM user_reminder_deliveries d "
                "JOIN user_reminder_schedules s ON s.id=d.schedule_id JOIN user_reminder_texts t ON t.id=s.text_id "
                "JOIN service_confirmations c USING(service_id,issue_id)"
            ).fetchone()), (text, "new", editor.ONE, "declined"))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_unexpected_child_blocks_rebuild_before_cascade(self):
        text = self.r.upsert_user_text(111, "sound", editor.ROLE, "old")
        with self.r._connection() as db:
            db.execute("CREATE TABLE extra(id REFERENCES user_reminder_texts(id) ON DELETE CASCADE)")
            db.execute("INSERT INTO extra VALUES (?)", (text,))
        with self.assertRaisesRegex(ValueError, "Неизвестная ссылка"):
            self.migrate()
        with self.r._connection() as db:
            self.assertEqual(db.execute("SELECT id FROM extra").fetchone()[0], text)

    def test_old_startup_cannot_drop_contact_ids(self):
        self.migrate()
        with self.r._connection() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DROP TABLE IF EXISTS responsible_contacts_v2")
            self.assertTrue(db.execute("SELECT contact_id FROM responsible_contacts").fetchone())

    def test_replacements_reference_the_saved_revision_after_overwrite(self):
        self.fixture.publish()
        for account, name in ((112, "B"), (113, "C")):
            self.r.set_replacement("sound", editor.ONE, editor.ROLE, "A", name, account, "", "admin", editor.ADMIN)
            self.migrate()
            with self.r._connection() as db:
                self.assertEqual(tuple(db.execute(
                    "SELECT s.new_name,r.historical FROM service_replacements s "
                    "JOIN replacements r USING(replacement_id,service_id,issue_id,revision)"
                ).fetchone()), (name, 0))

    def test_pending_binding_cannot_follow_a_new_namesake(self):
        self.migrate()
        self.r.add_username_binding(editor.ADMIN, "sound", "new", editor.ROLE, "test_pending")
        pending, = self.r.take_username_bindings("test_pending")
        self.assertIsNone(pending["membership_id"])
        self.r.bind_service_member(editor.ADMIN, "sound", "new", 555)
        with self.assertRaisesRegex(ValueError, "Состав изменился"):
            self.r.set_responsible_contact(editor.ADMIN, "sound", editor.ROLE, "new", 666,
                                           from_username=True, expected_membership=pending["membership_id"])

    def test_dependency_has_scoped_id_and_cascades_with_its_task(self):
        self.migrate()
        self.r.set_task_dependency(editor.ADMIN, "sound", editor.ROLE, [editor.OTHER], mode="preferred")
        with self.r._connection() as db:
            issue = db.execute("SELECT issue_id FROM service_task_dependencies WHERE service_id='sound'").fetchone()[0]
            self.assertIsNotNone(issue)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE service_task_dependencies SET service_id='kitchen' WHERE issue_id=?", (issue,))
            db.execute("DELETE FROM service_tasks WHERE issue_id=?", (issue,))
            self.assertIsNone(db.execute("SELECT 1 FROM service_task_dependencies WHERE issue_id=?", (issue,)).fetchone())

    def test_pre_migration_request_requires_reissue(self):
        self.r.add_username_binding(1001, "sound", "New", "", "temporary", [])
        self.migrate()
        self.assertNotIn("temporary", self.r.pending_usernames())
        self.assertIsNone(self.r.username_binding("sound", "New"))
        self.assertFalse(self.r.take_username_bindings("temporary"))
        self.r.add_username_binding(1001, "sound", "New", "", "temporary", [])
        self.assertEqual(len(self.r.take_username_bindings("temporary")), 1)

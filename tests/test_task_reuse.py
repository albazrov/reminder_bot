"""Task labels shared with live rights fail closed, historical evidence survives."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from bot.identity_rehearsal import prepare_test_catalog
from bot.service_registry import ServiceRegistry


class TaskReuseTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.r = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.r.initialize(1001, -10001)
        self.r.add_service_task(1001, "sound", "Repeat")
        prepare_test_catalog(self.r)

    def remove(self):
        with self.r._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name='Repeat'")

    def assert_rejected(self):
        with self.assertRaisesRegex(ValueError, "прежней задачи"):
            self.r.add_service_task(1001, "sound", "Repeat")
        with closing(self.r._connect()) as db:
            self.assertFalse(db.execute(
                "SELECT 1 FROM service_tasks WHERE service_id='sound' AND name='Repeat'"
            ).fetchone())
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertFalse(db.execute("SELECT 1 FROM identity_pending").fetchone())

    def test_existing_roster_and_weekly_json_cannot_grant_the_new_task(self):
        self.r.set_service_member_tasks(1001, "sound", "A", ["Repeat"])
        self.r.set_service_member_week_tasks(1001, "sound", "A", ["Repeat", "звук"])
        self.remove()
        self.assert_rejected()
        self.r.set_service_member_tasks(1001, "sound", "A", [])
        self.assert_rejected()
        self.r.set_service_member_week_tasks(1001, "sound", "A", [])
        self.r.add_service_task(1001, "sound", "Repeat")
        prepare_test_catalog(self.r)

    def test_contacts_block_only_the_affected_service(self):
        self.r.set_responsible_contact(1001, "sound", "Repeat", "A", 111)
        self.remove()
        self.r.add_service_task(1001, "kitchen", "Repeat")
        self.assert_rejected()
        self.assertEqual(self.r.list_user_tasks(111, "sound"), ["Repeat"])
        self.assertFalse(self.r.list_user_tasks(111, "kitchen"))
        self.r.remove_service_member(1001, "sound", "A")
        self.r.add_service_task(1001, "sound", "Repeat")
        self.assertFalse(self.r.list_user_tasks(111, "sound"))

    def test_group_and_personal_reminders_each_keep_the_old_identity(self):
        with self.r._connection() as db:
            db.execute("INSERT INTO group_reminders(service_id,task,reminder_days,reminder_time) "
                       "VALUES ('sound','Repeat',1,'12:00')")
            db.execute("INSERT INTO user_reminder_texts(service_id,task,actor_id,body) "
                       "VALUES ('sound','Repeat',111,'text')")
        self.remove()
        self.assert_rejected()
        with self.r._connection() as db:
            db.execute("DELETE FROM group_reminders WHERE service_id='sound' AND task='Repeat'")
        self.assert_rejected()
        with self.r._connection() as db:
            db.execute("DELETE FROM user_reminder_texts WHERE service_id='sound' AND task='Repeat'")
        self.r.add_service_task(1001, "sound", "Repeat")

    def test_pending_binding_by_roster_tasks_is_checked_even_without_a_direct_task(self):
        self.r.add_username_binding(1001, "sound", "A", "", "temporary", ["Repeat"])
        self.remove()
        self.assert_rejected()
        with self.r._connection() as db:
            db.execute("UPDATE username_bindings SET created_at='2000-01-01'")
        self.r.add_service_task(1001, "sound", "Repeat")
        prepare_test_catalog(self.r)

    def test_closed_poll_is_history_and_does_not_block_recreation(self):
        with self.r._connection() as db:
            db.execute("INSERT INTO readiness_runs(service_id,month,status,options_json,created_at) "
                       "VALUES ('sound','2027-01','open',?,CURRENT_TIMESTAMP)",
                       (json.dumps([{"tasks": ["Repeat"]}]),))
        self.remove()
        self.assert_rejected()
        with self.r._connection() as db:
            db.execute("UPDATE readiness_runs SET status='closed'")
        self.r.add_service_task(1001, "sound", "Repeat")
        prepare_test_catalog(self.r)

    def test_confirmation_retains_the_original_task(self):
        with self.r._connection() as db:
            self.r._save_confirmation(db, "sound", "2025-01-05", "Repeat", 111, "A", "confirmed")
        self.remove()
        self.assert_rejected()

    def test_replacement_retains_the_original_task(self):
        self.r.set_replacement("sound", "2025-01-05", "Repeat", "A", "B", None, "", "admin", 1001)
        self.remove()
        self.assert_rejected()

    def test_expired_request_does_not_change_the_next_request_owner(self):
        self.r.add_username_binding(1001, "sound", "Alex", "Repeat", "alice", [])
        with self.r._connection() as db:
            db.execute("UPDATE username_bindings SET created_at='2000-01-01'")
        self.remove()
        self.r.add_service_task(1001, "sound", "Repeat")
        self.r.add_username_binding(1001, "sound", "Bob", "Repeat", "bobby", [])
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            row = db.execute("SELECT b.issue_id,t.issue_id FROM username_bindings b "
                             "JOIN service_tasks t ON t.service_id=b.service_id AND t.name=b.task "
                             "WHERE b.username='bobby'").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], row[1])

    def test_reissued_membership_request_uses_new_generation_of_task(self):
        def request():
            self.r.add_username_binding(1001, "sound", "Lex", "", "lexlex", ["Repeat"])

        request()
        with self.r._connection() as db:
            db.execute("UPDATE username_bindings SET created_at='2000-01-01'")
        self.remove()
        self.r.add_service_task(1001, "sound", "Repeat")
        prepare_test_catalog(self.r)
        request()
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            rows = db.execute(
                "SELECT x.issue_id, t.issue_id FROM identity_sources x "
                "JOIN service_tasks t ON t.service_id=x.service_id "
                "WHERE x.source_table='username_bindings' AND t.name='Repeat' "
                "AND x.retired_at IS NULL AND json_extract(x.source_key,'$[0]')='Lex'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], rows[0][1])

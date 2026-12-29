"""Upgrade an existing projection and exercise the readers used by both interfaces."""
from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3
import tempfile
import unittest

from bot import identity_sync, identity_rehearsal
from bot.notifier import build_personal_answer_kb
from bot.service_registry import ServiceRegistry, task_token
from scripts.audit_identity_usage import inspect_python


class RelationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.r = ServiceRegistry(Path(tmp.name) / "registry.sqlite3")
        self.r.initialize(1001, -10001)
        self.r.add_service_task(1001, "sound", "Repeat")
        self.r.bind_service_member(1001, "sound", "A", 111, tasks=["Repeat"])
        self.r.bind_service_member(1001, "kitchen", "A", 222)
        self.rid = self.r.add_group_reminder(1001, "sound", 2, "12:02", task="Repeat")
        identity_rehearsal.prepare_test_catalog(self.r)

    def test_existing_schema_upgrade_and_guarded_repeat(self):
        with closing(self.r._connect()) as db, db:
            db.execute("DROP TABLE group_reminder_issues")
            prior = identity_sync._checksum(identity_sync._schema(db), identity_sync._installed_triggers(db))
            self.assertEqual(prior, identity_sync.PRE_REMINDER_CHECKSUM)
            db.execute("UPDATE identity_projection SET checksum=?", (prior,))
        for _ in range(2):
            identity_rehearsal.prepare_catalog(self.r, environment="prod", revision="a"*40)
        self.assertEqual(len(list(self.r.path.parent.glob("before-identity-*/restore"))), 1)
        self.r.set_service_task_day(1001, "sound", "Repeat", -2)
        self.assertEqual(self.r.get_group_reminder(self.rid)["task_day"], -2)
        with closing(self.r._connect()) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE group_reminder_issues SET service_id='kitchen'")
            db.rollback()
            db.execute("DELETE FROM group_reminder_issues")
            db.commit()
        with self.assertRaisesRegex(ValueError, "связь напоминания"):
            identity_rehearsal.prepare_test_catalog(self.r)

    def test_group_create_and_merge_reject_another_issue_before_writing(self):
        issues = {t["name"]: int(t["key"]) for t in self.r.task_picker_rows("sound")}
        before = self.r.list_group_reminders("sound")
        with self.assertRaisesRegex(ValueError, "изменилась"):
            self.r.add_group_reminder(1001, "sound", 1, "12:04", task="Repeat", issue_id=issues["звук"])
        with self.assertRaisesRegex(ValueError, "изменилась"):
            self.r.merge_group_reminder(1001, self.rid, "new", expected_slot=(2, "12:02"),
                                        expected_task="Repeat", expected_issue_id=issues["звук"])
        with self.assertRaisesRegex(ValueError, "изменились"):
            self.r.merge_group_reminder(1001, self.rid, "new", expected_slot=(2, "12:02"),
                                        expected_task=None)
        self.assertEqual(self.r.list_group_reminders("sound"), before)

    def test_group_scope_update_and_delete(self):
        def link():
            with closing(self.r._connect()) as db:
                return db.execute("SELECT i.name FROM group_reminder_issues g JOIN issues i "
                                  "USING(service_id,issue_id) WHERE reminder_id=?", (self.rid,)).fetchone()
        self.assertEqual(link()[0], "Repeat")
        self.r.set_group_reminder_task(1001, self.rid, None)
        self.assertIsNone(link())
        self.r.set_group_reminder_task(1001, self.rid, "звук")
        self.assertEqual(link()[0], "звук")
        self.r.delete_group_reminder(1001, self.rid)
        self.assertIsNone(link())

    def test_membership_not_the_display_name_selects_personal_day(self):
        with closing(self.r._connect()) as db:
            membership = dict(db.execute("SELECT service_id,membership_id FROM service_members WHERE name='A'"))
        with self.assertRaises(ValueError):
            self.r.set_service_member_day(1001, "sound", "A", -1, membership_id=membership["kitchen"])
        self.r.set_service_member_day(1001, "sound", "A", -2, membership_id=membership["sound"])
        with closing(self.r._connect()) as db:
            self.assertEqual(dict(db.execute("SELECT service_id,day_offset FROM service_members WHERE name='A'")),
                             {"sound": -2, "kitchen": None})

    def test_answer_buttons_do_not_transfer_to_recreated_issue(self):
        def current_token():
            with closing(self.r._connect()) as db:
                issue = db.execute("SELECT issue_id FROM service_tasks WHERE service_id='sound' AND name='Repeat'").fetchone()[0]
            kb = build_personal_answer_kb("sound", date(2027, 1, 3), "Repeat", issue_id=issue)
            return kb.inline_keyboard[0][0].callback_data.split(":")[-1]
        old = current_token()
        legacy = task_token("Repeat")
        for token in (old, legacy):
            self.assertEqual(self.r.linked_task_by_token("sound", 111, token), "Repeat")
            self.assertIsNone(self.r.linked_task_by_token("kitchen", 222, token))
        self.r.remove_service_member(1001, "sound", "A")
        self.r.delete_group_reminder(1001, self.rid)
        with self.r._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name='Repeat'")
        self.r.add_service_task(1001, "sound", "Repeat")
        self.r.bind_service_member(1001, "sound", "A", 111, tasks=["Repeat"])
        self.assertEqual(self.r.linked_task_by_token("sound", 111, current_token()), "Repeat")
        for token in (old, legacy, "i0", "i-1", "i" + "f"*16):
            self.assertIsNone(self.r.linked_task_by_token("sound", 111, token))

    def test_task_setting_rejects_stale_id_and_does_not_change_other_task(self):
        issues = {t["name"]: int(t["key"]) for t in self.r.task_picker_rows("sound")}
        with self.assertRaisesRegex(ValueError, "изменилась"):
            self.r.set_service_task_enabled(1001, "sound", "Repeat", False, issue_id=issues["звук"])
        self.assertTrue(next(t["enabled"] for t in self.r.task_picker_rows("sound") if t["name"] == "Repeat"))
        self.r.set_service_task_difficulty(1001, "sound", "Repeat", 3, issue_id=issues["Repeat"])
        self.assertEqual(next(t["difficulty"] for t in self.r.task_picker_rows("sound") if t["name"] == "Repeat"), 3)

    def test_personal_text_stays_on_same_issue_and_keeps_schedule_id(self):
        key = self.r.ensure_user_text(111, "sound", "Repeat")
        self.assertEqual(self.r.upsert_user_text(111, "sound", "Repeat", "Test"), key)
        self.assertEqual(self.r.get_user_text(111, "sound", "Repeat")["body"], "Test")
        self.r.reset_user_text(111, "sound", "Repeat")
        self.assertIsNone(self.r.get_user_text(111, "sound", "Repeat")["body"])
        self.r.delete_user_text(111, "sound", "Repeat")
        self.assertIsNone(self.r.get_user_text(111, "sound", "Repeat"))

    def test_stale_telegram_card_cannot_edit_or_remove_recreated_namesake(self):
        old = self.r.member_card_owners("sound")["A"]
        self.r.remove_service_member(1001, "sound", "A", expected_membership=old)
        self.r.bind_service_member(1001, "sound", "A", 333, tasks=["Repeat"])
        new = self.r.member_card_owner("sound", "A")
        self.assertNotEqual(new, old)
        for method, args in (
            (self.r.set_service_member_tasks, (["звук"],)),
            (self.r.set_service_member_limit, ((1, 2),)),
            (self.r.set_service_member_week_tasks, ([],)),
            (self.r.set_service_member_short_name, ("Other",)),
            (self.r.set_member_together, ()),
            (self.r.add_username_binding, ("", "user_a")),
            (self.r.bind_service_member, (444,)),
            (self.r.remove_service_member, ()),
        ):
            with self.subTest(method=method.__name__), self.assertRaisesRegex(ValueError, "Состав изменился"):
                method(1001, "sound", "A", *args, expected_membership=old)
        with self.assertRaises(ValueError):
            self.r.set_service_member_day(1001, "sound", "A", -1, membership_id=old)
        self.assertEqual(self.r.member_card_owner("sound", "A"), new)
        self.r.set_service_member_limit(1001, "sound", "A", (1, 2), expected_membership=new)
        self.assertEqual(self.r.list_service_members("sound")[0]["month_limit"], (1, 2))

    def test_member_task_picker_rejects_recreated_or_disabled_task(self):
        mid = self.r.member_card_owner("sound", "A")
        self.r.add_service_task(1001, "sound", "Extra")
        self.r.set_service_member_tasks(1001, "sound", "A", ["Repeat"])

        def stale():
            for edit in (self.r.set_service_member_tasks, self.r.set_service_member_week_tasks):
                with self.assertRaisesRegex(ValueError, "Список задач изменился"):
                    edit(1001, "sound", "A", ["Repeat", "Extra"],
                         expected_membership=mid, expected_tasks=version)
        version = self.r.member_task_revision("sound")
        self.r.set_service_task_enabled(1001, "sound", "Extra", False)
        stale()
        self.r.set_service_task_enabled(1001, "sound", "Extra", True)
        with self.r._connection() as db:
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name='Extra'")
        self.r.add_service_task(1001, "sound", "Extra")
        stale()
        self.assertEqual(self.r.list_service_members("sound")[0]["tasks"], ["Repeat"])

    def test_source_scan_separates_labels_from_id_checks(self):
        hits = list(inspect_python('db.execute("SELECT * FROM t WHERE name=?")\n'
                                   'db.execute("SELECT user_id FROM t WHERE name=?")\n'
                                   'rows.get(person["name"])\nrows.get(person["user_id"])'))
        self.assertEqual(sorted(hits), [(1, "sql_review"), (2, "sql_with_id"), (3, "python_label_key")])

    def test_scanner_reports_aliases_and_replacements_but_not_their_ids(self):
        for label in ("peer_name", "old_name", "new_name", "short_name", "local_name"):
            with self.subTest(label=label):
                source = f'keys.get(link["{label}"])\nkeys.get({label})\nkeys.get(link["membership_id"])'
                self.assertEqual(sorted(inspect_python(source)),
                                 [(1, "python_label_key"), (2, "python_label_key")])

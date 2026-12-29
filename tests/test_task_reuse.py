"""Task labels shared with live rights fail closed, historical evidence survives."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest

from bot import identity_catalog, identity_rehearsal
from bot.identity_rehearsal import prepare_test_catalog
from bot.service_registry import ServiceRegistry, StaleReplacementRequest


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

    def test_deleted_task_contact_cannot_answer_or_receive_for_excel_namesake(self):
        self.r.set_service_enabled(1001, "sound", True)
        self.r.bind_service_member(1001, "sound", "A", 111, tasks=["Repeat"])
        text = self.r.ensure_user_text(111, "sound", "Repeat")
        self.r.add_schedule(text, 1, "18:00")
        self.r.set_user_notifications_enabled(111, "sound", True)

        def enabled():
            return [r for r in self.r.list_enabled_user_reminder_schedules(111) if r["text_id"] == text]

        self.assertTrue(enabled())
        self.remove()
        self.replacement_poll("excel")
        self.assertFalse(enabled())
        self.assertIsNone(self.r.contact_name_among("sound", "Repeat", ["A"], 111))
        with self.assertRaises(PermissionError):
            self.r.set_assignment_answer("sound", "2027-01-03", "Repeat", 111, "confirmed")
        with closing(self.r._connect()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM service_confirmations").fetchall())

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

    def replacement_poll(self, poll):
        self.r.create_replacement_poll(
            poll, "sound", "2027-01-03", "Repeat", "A", None, -55, 1, None, "2027-01-02T18:00",
        )

    def task_id(self):
        with closing(self.r._connect()) as db:
            return db.execute(
                "SELECT issue_id FROM service_tasks WHERE service_id='sound' AND name='Repeat'"
            ).fetchone()[0]

    def assert_poll_issues(self, expected):
        with closing(self.r._connect()) as db:
            self.assertEqual(dict(db.execute(
                "SELECT poll_id,issue_id FROM identity_polls WHERE service_id='sound' AND kind='replacement'"
            )), expected)
            self.assertEqual(dict(db.execute(
                "SELECT json_extract(source_key,'$[0]'),issue_id FROM identity_sources "
                "WHERE source_table='replacement_polls' AND service_id='sound' AND retired_at IS NULL"
            )), expected)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_only_the_referenced_open_replacement_poll_blocks_reuse(self):
        old = self.task_id()
        self.replacement_poll("first")
        self.assertTrue(self.r.record_poll_answer("first", 111, "", "B", True))
        self.remove()
        self.assert_rejected()
        self.assertTrue(self.r.close_replacement_poll("first"))
        self.r.add_service_task(1001, "sound", "Repeat")
        current = self.task_id()
        self.assertNotEqual(old, current)
        self.replacement_poll("second")
        prepare_test_catalog(self.r)
        self.r.set_service_task_enabled(1001, "sound", "Repeat", False)
        self.r.set_service_task_enabled(1001, "sound", "Repeat", True)
        self.assert_poll_issues({"first": old, "second": current})
        self.assertEqual(len(self.r.list_poll_answers("first")), 1)
        self.remove()
        self.assert_rejected()

    def test_removed_task_cannot_claim_an_excel_only_request(self):
        day = "2027-01-03"
        args = ("sound", day, "Repeat", "A")
        self.replacement_poll("deleted")
        self.r.close_replacement_poll("deleted")
        self.remove()
        self.assertIsNone(self.r.find_active_replacement_request(*args))
        self.assertEqual(self.r.list_unfilled_replacement_requests(day), [])
        with self.assertRaises(StaleReplacementRequest):
            self.r.set_replacement(*args, "B", None, "", "admin", 1001, request_id="deleted", claim_request=True)
        self.replacement_poll("excel")
        prepare_test_catalog(self.r)
        self.assertEqual(self.r.find_active_replacement_request(*args)["poll_id"], "excel")
        self.assertEqual([p["poll_id"] for p in self.r.list_unfilled_replacement_requests(day)], ["excel"])
        self.assertTrue(self.r.set_replacement(
            *args, "B", None, "", "admin", 1001, request_id="excel", claim_request=True,
        ))

    def test_excel_replacements_do_not_inherit_the_previous_dates_task(self):
        old = self.task_id()
        self.r.set_replacement("sound", "2026-12-27", "Repeat", "A", "X", None, "", "admin", 1001)
        self.r.set_replacement("sound", "2026-12-27", "Repeat", "A", "B", None, "", "admin", 1001)
        with closing(self.r._connect()) as db:
            original = tuple(db.execute("SELECT replacement_id,issue_id FROM service_replacements").fetchone())
        self.remove()
        self.r.set_replacement("sound", "2027-01-10", "Repeat", "A", "C", None, "", "admin", 1001)
        self.replacement_poll("excel")
        self.r.set_replacement("sound", "2027-01-03", "Repeat", "A", "D", None, "", "admin", 1001,
                               request_id="excel", claim_request=True)
        self.r.set_replacement("sound", "2027-01-10", "Repeat", "A", "E", None, "", "admin", 1001)
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            excel = db.execute("SELECT issue_id FROM identity_polls WHERE poll_id='excel'").fetchone()[0]
            self.assertNotEqual(old, excel)
            self.assertEqual(original, tuple(db.execute(
                "SELECT replacement_id,issue_id FROM service_replacements WHERE event_date='2026-12-27'"
            ).fetchone()))
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT event_date,issue_id,historical FROM replacements ORDER BY replacement_id"
            )], [("2026-12-27", old, 1), ("2026-12-27", old, 0), ("2027-01-10", excel, 1),
                 ("2027-01-03", excel, 0), ("2027-01-10", excel, 0)])
            self.assertEqual(dict(db.execute(
                "SELECT json_extract(source_key,'$[0]'),issue_id FROM identity_sources "
                "WHERE source_table='service_replacement_history' AND retired_at IS NULL"
            )), {"2026-12-27": old, "2027-01-10": excel})
            self.assertEqual(dict(db.execute("SELECT event_date,issue_id FROM service_replacements")),
                             {"2026-12-27": old, "2027-01-03": excel, "2027-01-10": excel})
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_excel_substitute_and_automatic_confirmation_use_the_new_task(self):
        old = self.task_id()
        with self.r._connection() as db:
            self.r._save_confirmation(db, "sound", "2026-12-27", "Repeat", 111, "A", "confirmed")
        self.remove()
        self.replacement_poll("excel")
        self.r.bind_service_member(1001, "sound", "B", 222, tasks=["Repeat"])
        self.assertTrue(self.r.set_replacement(
            "sound", "2027-01-03", "Repeat", "A", "B", 222, "", "admin", 1001,
            request_id="excel", claim_request=True, confirm_substitute=True, expect_current=True,
        ))
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            excel = db.execute("SELECT issue_id FROM identity_polls WHERE poll_id='excel'").fetchone()[0]
            self.assertNotEqual(old, excel)
            self.assertEqual(dict(db.execute("SELECT event_date,issue_id FROM service_confirmations")),
                             {"2026-12-27": old, "2027-01-03": excel})
            self.assertEqual(db.execute("SELECT issue_id FROM service_replacements").fetchone()[0], excel)

    def test_prior_confirmation_blocks_a_different_task_on_the_same_day(self):
        old = self.task_id()
        day = "2027-01-03"
        with self.r._connection() as db:
            self.r._save_confirmation(db, "sound", day, "Repeat", 111, "A", "confirmed")
        self.remove()
        self.replacement_poll("excel")
        self.r.bind_service_member(1001, "sound", "B", 222, tasks=["Repeat"])
        with self.assertRaises(StaleReplacementRequest):
            self.r.set_replacement("sound", day, "Repeat", "A", "B", 222, "", "admin", 1001,
                                   request_id="excel", claim_request=True, confirm_substitute=True)
        with self.assertRaises(StaleReplacementRequest):
            self.r.set_confirmation("sound", day, "Repeat", 222, "confirmed")
        self.assertFalse(self.r.get_replacement_poll("excel")["filled"])
        self.assertFalse(self.r.list_replacements("sound", day))
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT telegram_id,issue_id,status FROM service_confirmations"
            )], [(111, old, "confirmed")])

    def test_excel_reminder_rules_and_binding_requests_keep_their_own_tasks(self):
        old = self.task_id()
        self.r.bind_service_member(1001, "sound", "A", 111, tasks=["Repeat"])
        first = self.r.ensure_user_text(111, "sound", "Repeat")
        self.r.add_schedule(first, 1, "18:00")
        self.r.add_username_binding(1001, "sound", "Guest", "Repeat", "old_guest")
        with self.r._connection() as db:
            db.execute("UPDATE username_bindings SET created_at='2000-01-01'")
        self.remove()
        self.r.bind_service_member(1001, "sound", "B", 222, tasks=["Repeat"])
        second = self.r.ensure_user_text(222, "sound", "Repeat")
        self.r.add_schedule(second, 1, "18:00")
        self.r.add_username_binding(1001, "sound", "Guest2", "Repeat", "next_guest")
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            excel = db.execute("SELECT issue_id FROM responsible_contacts WHERE telegram_id=222").fetchone()[0]
            self.assertNotEqual(old, excel)
            self.assertEqual(dict(db.execute("SELECT id,issue_id FROM user_reminder_texts")),
                             {first: old, second: excel})
            self.assertEqual(dict(db.execute("SELECT text_id,issue_id FROM identity_reminder_rules")),
                             {first: old, second: excel})
            self.assertEqual(dict(db.execute("SELECT name,issue_id FROM username_bindings")),
                             {"Guest": old, "Guest2": excel})
        self.r.add_username_binding(1001, "sound", "Guest", "Repeat", "new_guest")
        prepare_test_catalog(self.r)
        with closing(self.r._connect()) as db:
            self.assertEqual(dict(db.execute("SELECT name,issue_id FROM username_bindings")),
                             {"Guest": excel, "Guest2": excel})

    def test_same_day_replacement_of_a_deleted_task_cannot_be_overwritten(self):
        args = ("sound", "2027-01-03", "Repeat", "A")
        self.r.set_replacement(*args, "B", None, "", "admin", 1001)
        self.remove()
        self.replacement_poll("excel")
        for request in ({}, {"request_id": "excel", "claim_request": True}):
            with self.assertRaises(StaleReplacementRequest):
                self.r.set_replacement(*args, "C", None, "", "admin", 1001, **request)
        self.assertFalse(self.r.get_replacement_poll("excel")["filled"])
        self.assertEqual(self.r.list_replacements(*args[:2])[0]["new_name"], "B")
        with closing(self.r._connect()) as db:
            self.assertFalse(db.execute("SELECT 1 FROM service_replacement_history").fetchall())
            self.assertEqual(db.execute("SELECT COUNT(*) FROM replacements").fetchone()[0], 1)

    def test_closed_request_does_not_claim_a_recreated_task(self):
        day = "2027-01-03"
        self.replacement_poll("previous")
        self.r.close_replacement_poll("previous")
        self.remove()
        self.r.add_service_task(1001, "sound", "Repeat")
        args = ("sound", day, "Repeat", "A")
        self.assertIsNone(self.r.find_active_replacement_request(*args))
        self.assertEqual(self.r.list_unfilled_replacement_requests(day), [])
        self.replacement_poll("current")
        self.assertEqual(self.r.find_active_replacement_request(*args)["poll_id"], "current")
        self.assertEqual([p["poll_id"] for p in self.r.list_unfilled_replacement_requests(day)], ["current"])
        with self.assertRaises(StaleReplacementRequest):
            self.r.set_replacement(*args, "B", None, "", "admin", 1001, request_id="previous", claim_request=True)
        self.assertEqual(self.r.list_replacements("sound", day), [])
        self.assertFalse(self.r.get_replacement_poll("previous")["filled"])
        self.assertTrue(self.r.set_replacement(
            *args, "B", None, "", "admin", 1001, request_id="current", claim_request=True,
        ))
        self.assertTrue(self.r.get_replacement_poll("current")["filled"])

    def test_exchange_only_closes_requests_of_the_current_task(self):
        day = "2027-01-03"
        self.replacement_poll("previous")
        self.r.close_replacement_poll("previous")
        self.remove()
        self.r.add_service_task(1001, "sound", "Repeat")
        self.r.set_responsible_contact(1001, "sound", "Repeat", "A", 111)
        self.r.set_responsible_contact(1001, "sound", "Repeat", "B", 222)
        self.r.import_excel_plan(1001, "sound", "2027-01", dates=[day],
                                 tasks=[{"name": "Repeat", "needed": 1}], slots={day: {"Repeat": ["A"]}}, days={})
        self.replacement_poll("current")
        change = {"event_date": date.fromisoformat(day), "task": "Repeat", "old_name": "A",
                  "substitute": {"name": "B", "telegram_id": 222}}
        self.assertEqual(self.r.set_replacement_batch("sound", [change], actor_id=1001), ["current"])
        self.assertFalse(self.r.get_replacement_poll("previous")["filled"])
        self.assertTrue(self.r.get_replacement_poll("current")["filled"])

    def test_migration_splits_legacy_poll_source_without_reassigning_the_old_task(self):
        self.r = ServiceRegistry(self.r.path.with_name("legacy.sqlite3"))
        self.r.initialize(1001, -10001)
        self.r.add_service_task(1001, "sound", "Repeat")
        for poll in ("one", "two"):
            self.replacement_poll(poll)
            self.r.close_replacement_poll(poll)
        with self.r._connection() as db:
            db.execute("BEGIN")
            db.execute("CREATE TABLE identity_migrations(version INTEGER PRIMARY KEY, checksum TEXT NOT NULL, "
                       "applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            db.execute("INSERT INTO identity_migrations(version,checksum) VALUES (?,?)",
                       identity_rehearsal._PREVIOUS_CATALOG)
            identity_catalog.create_catalog(db)
            identity_catalog.backfill_catalog(db)
            source, old = db.execute(
                "SELECT source_id,issue_id FROM identity_sources WHERE source_table='replacement_polls' "
                "AND source_key='[\"Repeat\"]'"
            ).fetchone()
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name='Repeat'")
            identity_catalog.backfill_catalog(db)
        self.r.add_service_task(1001, "sound", "Repeat")
        prepare_test_catalog(self.r)
        current = self.task_id()
        self.assertNotEqual(old, current)
        self.replacement_poll("three")
        prepare_test_catalog(self.r)
        self.assert_poll_issues({"one": old, "two": old, "three": current})
        with closing(self.r._connect()) as db:
            self.assertTrue(db.execute(
                "SELECT 1 FROM identity_sources WHERE source_id=? AND issue_id=? AND retired_at IS NOT NULL",
                (source, old),
            ).fetchone())

    def test_confirmation_retains_the_original_task(self):
        with self.r._connection() as db:
            self.r._save_confirmation(db, "sound", "2025-01-05", "Repeat", 111, "A", "confirmed")
        self.remove()
        self.assert_rejected()

    def test_replacement_retains_the_original_task(self):
        self.r.set_replacement("sound", "2025-01-05", "Repeat", "A", "B", None, "", "admin", 1001)
        self.remove()
        self.assert_rejected()

    def test_empty_binding_cannot_inherit_a_deleted_roster_task(self):
        self.r.set_service_member_tasks(1001, "sound", "A", ["Repeat"])
        self.r.add_username_binding(1001, "sound", "A", "", "old_guest", [])
        self.remove()
        request, = self.r.take_username_bindings("old_guest")
        with self.assertRaisesRegex(ValueError, "Задачи изменились"):
            self.r.bind_service_member(
                1001, "sound", "A", 111, tasks=request["tasks"], from_username=True,
                expected_membership=request["membership_id"], expected_issues=request["issue_ids"],
            )
        self.replacement_poll("excel")
        with self.assertRaisesRegex(ValueError, "Задачи изменились"):
            self.r.bind_service_member(1001, "sound", "A", 111)
        self.assertFalse(self.r.list_user_tasks(111, "sound"))
        with closing(self.r._connect()) as db:
            self.assertIsNone(db.execute(
                "SELECT telegram_id FROM service_members WHERE service_id='sound' AND name='A'"
            ).fetchone()[0])

    def test_rebinding_cannot_copy_a_contact_from_a_deleted_task(self):
        self.r.set_responsible_contact(1001, "sound", "Repeat", "A", 111)
        self.remove()
        self.replacement_poll("excel")
        with self.assertRaisesRegex(ValueError, "Задачи изменились"):
            self.r.set_responsible_contact(1001, "sound", "звук", "A", 222)
        self.assertEqual(self.r.list_user_tasks(111, "sound"), ["Repeat"])
        self.assertFalse(self.r.list_user_tasks(222, "sound"))

    def test_removed_task_cannot_be_claimed_by_a_pending_username(self):
        self.r.add_username_binding(1001, "sound", "Guest", "Repeat", "old_guest")
        self.r.add_username_binding(1001, "sound", "Roster", "", "old_roster", ["звук", "Repeat"])
        self.remove()
        self.assertEqual(self.r.pending_usernames(), set())
        for person, handle in (("Guest", "old_guest"), ("Roster", "old_roster")):
            self.assertIsNone(self.r.username_binding("sound", person))
            self.assertEqual(self.r.take_username_bindings(handle), [])
        # A new request for an Excel-only task does not validate the old requests.
        self.r.add_username_binding(1001, "sound", "Current", "Repeat", "old_guest")
        current, = self.r.take_username_bindings("old_guest")
        self.assertEqual(current["name"], "Current")
        self.assertEqual(self.r.pending_usernames(), set())
        self.r.set_responsible_contact(
            1001, "sound", "Repeat", current["name"], 222, from_username=True,
            expected_membership=current["membership_id"], expected_issues=current["issue_ids"],
        )
        self.assertEqual(self.r.list_user_tasks(222, "sound"), ["Repeat"])
        prepare_test_catalog(self.r)

    def test_username_tasks_are_rechecked_after_dequeue_before_the_contact_write(self):
        old = self.task_id()
        self.r.add_username_binding(1001, "sound", "Guest", "Repeat", "old_guest")
        self.r.add_username_binding(1001, "sound", "Roster", "", "old_roster", ["звук", "Repeat"])
        direct, = self.r.take_username_bindings("old_guest")
        roster, = self.r.take_username_bindings("old_roster")
        self.assertEqual(direct["issue_ids"], {"Repeat": old})
        self.assertEqual(roster["issue_ids"]["Repeat"], old)
        self.remove()
        self.r.add_service_task(1001, "sound", "Repeat")
        self.assertNotEqual(old, self.task_id())
        with self.assertRaisesRegex(ValueError, "Задачи изменились"):
            self.r.set_responsible_contact(
                1001, "sound", direct["task"], direct["name"], 222, from_username=True,
                expected_membership=direct["membership_id"], expected_issues=direct["issue_ids"],
            )
        with self.assertRaisesRegex(ValueError, "Задачи изменились"):
            self.r.bind_service_member(
                1001, "sound", roster["name"], 333, tasks=roster["tasks"], from_username=True,
                expected_membership=roster["membership_id"], expected_issues=roster["issue_ids"],
            )
        self.assertFalse(self.r.list_service_members("sound"))
        self.assertFalse(self.r.list_responsible_contacts(1001, "sound"))
        prepare_test_catalog(self.r)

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

"""The same roster and pair operations before and after the membership cutover."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bot import identity_rehearsal, identity_sync, member_key_migration as keys
from bot.excel_parser import RosterMember
from bot.service_registry import ServiceRegistry


class MemberKeyMigrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.r = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.r.initialize(1001, -10001)
        for sid in ("sound", "kitchen"):
            self.r.set_service_enabled(1001, sid, True)
        for service, name, account in (
            ("sound", "A", 111), ("sound", "Alias", 111),
            ("sound", "B", 222), ("kitchen", "A", 333),
        ):
            self.r.bind_service_member(1001, service, name, account)
        self.r.set_member_together(1001, "sound", "A", "kitchen", "A")

    def migrate(self):
        return identity_rehearsal.prepare_test_catalog(self.r)

    def rows(self, sql, args=()):
        with closing(self.r._connect()) as db:
            return [tuple(r) for r in db.execute(sql, args)]

    def check_integrity(self):
        self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.rows("PRAGMA foreign_key_check"), [])
        self.assertEqual(self.rows("SELECT * FROM identity_pending"), [])
        with closing(self.r._connect()) as db:
            db.execute("BEGIN")
            for stage in identity_sync.STAGES:
                self.assertEqual(stage.discrepancies(db), [])

    def test_existing_aliases_pair_and_order_survive_restart(self):
        original = self.r.list_service_members("sound")
        self.migrate()
        sql = "SELECT rowid,service_id,name,membership_id FROM service_members ORDER BY rowid"
        rows = self.rows(sql)
        self.assertEqual([r[2] for r in rows], ["A", "Alias", "B", "A"])
        self.assertEqual(rows[0][3], rows[1][3])
        self.assertNotEqual(rows[0][3], rows[3][3])
        self.assertEqual(self.rows(
            "SELECT membership_id,peer_membership_id FROM member_together WHERE service_id='sound'"
        ), [(rows[0][3], rows[3][3])])
        self.r.initialize(1001, -10001)
        self.migrate()
        self.assertEqual(self.rows(sql), rows)
        self.assertEqual(self.r.list_service_members("sound"), original)
        self.assertEqual(self.r.member_together("sound", "Alias"), {"service_id": "kitchen", "name": "A"})
        self.check_integrity()

    def test_alias_removal_changes_only_the_displayed_source(self):
        self.migrate()
        query = "SELECT membership_id,peer_membership_id FROM member_together ORDER BY membership_id"
        before = self.rows(query)
        self.r.add_service_admin(1001, "sound", 2002)
        self.r.remove_service_member(2002, "sound", "A")
        self.assertEqual(self.rows(query), before)
        self.assertEqual(self.r.member_together("kitchen", "A"), {"service_id": "sound", "name": "Alias"})
        with self.assertRaises(PermissionError):
            self.r.remove_service_member(2002, "sound", "Alias")
        self.r.remove_service_member(1001, "sound", "Alias")
        self.assertFalse(self.rows(query))
        self.check_integrity()

    def test_pair_cannot_follow_an_unverified_owner_or_foreign_membership(self):
        self.migrate()
        original = self.rows("SELECT * FROM member_together")
        with self.assertRaises(ValueError):
            self.r.bind_service_member(1001, "sound", "A", 999)
        with self.assertRaises(sqlite3.IntegrityError), self.r._connection() as db:
            db.execute("UPDATE member_together SET peer_service_id='sound' WHERE service_id='sound'")
        with self.assertRaises(sqlite3.IntegrityError), self.r._connection() as db:
            db.execute("DELETE FROM member_together WHERE service_id='sound'")
        self.assertEqual(self.rows("SELECT * FROM member_together"), original)
        self.check_integrity()

    def test_new_roster_import_manual_edit_and_unverified_rejoin(self):
        self.migrate()
        rows = [RosterMember("C", ("звук",))]
        self.r.sync_service_rosters({"sound": rows})
        query = "SELECT membership_id FROM service_members WHERE service_id='sound' AND name='C'"
        initial = self.rows(query)
        self.assertGreater(initial[0][0], 0)
        self.r.sync_service_rosters({"sound": []})
        self.r.sync_service_rosters({"sound": rows})
        self.assertNotEqual(initial, self.rows(query))
        self.r.set_responsible_contact(1001, "sound", "звук", "C", 444)
        self.r.set_service_member_tasks(1001, "sound", "C", ["звук"])
        self.r.sync_service_rosters({"sound": [RosterMember("C", ())]})
        self.assertEqual(self.rows("SELECT tasks_manual,telegram_id FROM service_members WHERE name='C'"), [(1, 444)])
        self.r.set_member_together(1001, "sound", "C", "sound", "B")
        self.assertEqual(self.r.member_together("sound", "B")["name"], "C")
        self.check_integrity()

    def test_unknown_schema_or_interrupted_copy_rolls_back(self):
        before = self.rows("SELECT rowid,* FROM service_members")
        with patch.object(keys, "_insert", side_effect=RuntimeError("interrupt")):
            with self.assertRaisesRegex(RuntimeError, "interrupt"):
                identity_rehearsal._migrate_copy(self.r)
        self.assertEqual(self.rows("SELECT rowid,* FROM service_members"), before)
        self.assertFalse(self.rows("SELECT 1 FROM sqlite_schema WHERE name='member_key_migrations'"))
        self.migrate()
        with self.r._connection() as db:
            db.execute("DROP TRIGGER roster_pair_insert")
        with self.assertRaises(keys.MemberKeyError):
            self.migrate()

    def test_ambiguous_source_and_unpaired_writes_cannot_commit(self):
        self.migrate()
        before = self.r.list_service_members("sound")
        statement = ("INSERT INTO service_members(service_id,name,source,updated_at) "
                     "VALUES ('sound',?,'manual',CURRENT_TIMESTAMP)")
        with self.assertRaises(ValueError), self.r._connection() as db:
            db.execute(statement, ("A",))
        with closing(self.r._connect()) as db:
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(statement, ("New",))
                db.execute("DELETE FROM identity_pending")
        self.assertEqual(self.r.list_service_members("sound"), before)
        self.check_integrity()

    def test_short_name_does_not_pass_to_a_namesake_after_exclusion(self):
        self.r.set_service_member_short_name(1001, "sound", "B", "Short")
        self.migrate()
        self.assertEqual(self.r.service_display_names("sound"), {"B": "Short"})
        self.r.remove_service_member(1001, "sound", "B")
        old, = self.rows("SELECT membership_id FROM service_member_exclusions")
        self.assertEqual(self.rows("SELECT membership_id FROM identity_exclusions"), [old])
        self.assertIsNotNone(old[0])
        self.r.sync_service_rosters({"sound": [RosterMember("B", ("звук",))]})
        self.assertFalse(self.rows("SELECT 1 FROM service_members WHERE name='B'"))
        self.r.set_responsible_contact(1001, "sound", "звук", "B", 877)
        self.assertEqual(self.r.service_display_names("sound"), {})
        self.assertEqual(self.rows("SELECT membership_id FROM service_display_names"), [old])
        self.assertIsNone(self.r.list_responsible_contacts(1001, "sound")[0]["short_name"])
        self.r.set_service_member_short_name(1001, "sound", "B", "Other")
        self.assertEqual(self.r.service_display_names("sound"), {"B": "Other"})
        self.assertNotEqual(self.rows("SELECT membership_id FROM service_display_names"), [old])
        self.check_integrity()

    def test_legacy_exclusion_keeps_source_id_without_guessing_an_owner(self):
        self.r.remove_service_member(1001, "sound", "B")
        before = self.rows("SELECT rowid,service_id,name,created_at FROM service_member_exclusions")
        self.migrate()
        self.assertEqual(self.rows(
            "SELECT exclusion_id,service_id,name,created_at FROM service_member_exclusions"
        ), before)
        self.assertEqual(self.rows("SELECT membership_id FROM identity_exclusions"), [(None,)])
        self.migrate()
        self.check_integrity()

    def test_contact_only_alias_and_ambiguous_contact(self):
        with self.r._connection() as db:
            self.r._write_contact(db, 1001, "sound", "звук", "C", 444, "")
        self.migrate()
        self.r.set_service_member_short_name(1001, "sound", "C", "First")
        self.assertEqual(self.r.service_display_names("sound"), {"C": "First"})
        with self.r._connection() as db:
            self.r._write_contact(db, 1001, "sound", "звук", "C", 555, "")
        self.assertEqual(self.r.service_display_names("sound"), {})
        self.assertTrue(all(c["short_name"] is None for c in self.r.list_responsible_contacts(1001, "sound")))
        with self.assertRaises(ValueError):
            self.r.set_service_member_short_name(1001, "sound", "C", "Other")
        self.check_integrity()

    def test_old_writer_cannot_change_owner_and_clear_only_the_original_guard(self):
        self.migrate()
        with closing(self.r._connect()) as db:
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("UPDATE service_members SET telegram_id=4321 WHERE name='B'")
                db.execute("DELETE FROM identity_pending")
        self.assertEqual(self.rows("SELECT telegram_id FROM service_members WHERE name='B'"), [(222,)])
        self.check_integrity()

    def test_return_without_an_account_does_not_inherit_personal_limits_or_tasks(self):
        self.migrate()
        row = RosterMember("New", ("звук",))
        self.r.sync_service_rosters({"sound": [row]})
        self.r.set_service_member_day(1001, "sound", "New", -3)
        self.r.set_service_member_limit(1001, "sound", "New", (1, 2))
        self.r.set_service_member_tasks(1001, "sound", "New", [])
        self.r.set_service_member_week_tasks(1001, "sound", "New", [])
        self.r.sync_service_rosters({"sound": []})
        self.r.sync_service_rosters({"sound": [row]})
        current, = [r for r in self.r.list_service_members("sound") if r["name"] == "New"]
        self.assertEqual(current["tasks"], ["звук"])
        self.assertFalse(current["tasks_manual"])
        for field in ("day_offset", "week_tasks", "month_limit"):
            self.assertIsNone(current[field])
        self.assertEqual(self.rows(
            "SELECT day_offset,month_min,month_max FROM memberships WHERE local_name='New' AND state='inactive'"
        ), [(-3, 1, 2)])
        self.check_integrity()

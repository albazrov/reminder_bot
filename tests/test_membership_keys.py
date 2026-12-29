"""Regression cases for membership-scoped editing and legacy imports."""
import unittest

from bot import identity_sync
from bot.excel_parser import RosterMember
from bot.schedule_editor import EditorConflict, _attach_memberships, execute
from bot.team_links import membership_alias, pair_members, pair_options, roster_entry
from tests.test_team_directory import TeamFixture


class MembershipKeysTest(TeamFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE services SET enabled=1 WHERE id IN ('kitchen','sound')")
        identity_sync.prepare(self.db)
        self.db.commit()

    def test_unlinked_rejoin_invalidates_even_an_identical_editor_snapshot(self):
        def read(action="load", **kw):
            return execute(self.registry, 1001, "sound", "2027-01", dict(action=action, **kw))

        rows = [RosterMember("Тестовый участник", ("звук",))]
        self.registry.sync_service_rosters({"sound": rows})
        before = read()
        self.registry.sync_service_rosters({"sound": []})
        self.registry.sync_service_rosters({"sound": rows})
        after = read()
        self.assertNotEqual(before["version"], after["version"])
        with self.assertRaises(EditorConflict):
            read("settings", version=before["version"])

    def test_existing_unique_name_index_is_replaced_without_losing_contacts(self):
        with self.db:
            self.db.execute("DROP INDEX idx_responsible_contacts_name")
            self.db.execute("CREATE UNIQUE INDEX idx_responsible_contacts_name "
                            "ON responsible_contacts(service_id,task,name)")
        self.registry.initialize(1001, -10001)
        with self.registry._connection() as db:
            db.execute(
                "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                "VALUES ('kitchen','A','Анна',9009,1001,CURRENT_TIMESTAMP)"
            )
        self.registry.initialize(1001, -10001)
        self.assertIsNone(self.registry.get_responsible_contact("kitchen", "A", "Анна"))
        rows = self.db.execute(
            "SELECT c.telegram_id,x.user_id FROM responsible_contacts c JOIN identity_sources x "
            "ON x.service_id=c.service_id AND x.source_key=json_array(c.task,c.telegram_id) "
            "WHERE c.service_id='kitchen' AND c.task='A' AND x.retired_at IS NULL "
            "AND x.source_table='responsible_contacts'"
        ).fetchall()
        self.assertEqual({row[0] for row in rows}, {3001, 9009})
        self.assertEqual(len({row[1] for row in rows}), 2)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_import_never_overwrites_a_previous_row_in_the_same_batch(self):
        before = self.registry.list_service_members("sound")
        with self.assertRaises(ValueError):
            self.registry.sync_service_rosters({"sound": [
                RosterMember("Ольга", ("A",)), RosterMember("Ольга", ("C",)),
            ]})
        self.assertEqual(self.registry.list_service_members("sound"), before)

    def test_roster_and_alias_require_the_same_service_and_membership(self):
        self.registry.set_service_member_short_name(1001, "kitchen", "Анна", "Аня К.")
        self.assertEqual(membership_alias(self.db, "kitchen", self.key), "Аня К.")
        self.assertEqual(membership_alias(self.db, "sound", self.key), "")
        self.assertIsNone(roster_entry(self.db, "sound", self.key))
        self.assertEqual(roster_entry(self.db, "kitchen", self.key)["telegram_id"], 3001)
        # A second card with the same visible name must not inherit the alias
        # or the Telegram binding even in the same service.
        user = self.db.execute("INSERT INTO users(display_name) VALUES ('Анна')").lastrowid
        other = self.db.execute(
            "INSERT INTO memberships(service_id,user_id,local_name,state) VALUES ('kitchen',?,'Анна','active')",
            (user,),
        ).lastrowid
        self.assertEqual(membership_alias(self.db, "kitchen", other), "")
        self.assertIsNone(roster_entry(self.db, "kitchen", other))

    def test_pair_is_chosen_by_membership_even_when_label_changes_in_a_view(self):
        self.registry.set_member_together(1001, "kitchen", "Анна", "sound", "Анна")
        services = {"sound": ("Звук", True), "kitchen": ("Кухня", True)}
        members = pair_members(self.db, services)
        anchor = members["kitchen", self.key]
        peer = next(row for (sid, _), row in members.items()
                    if sid == "sound" and row["user_id"] != anchor["user_id"])
        section = dict(service_id="kitchen", membership_id=self.key, local_name="Другая подпись")
        pair_options(self.db, services, members, anchor["user_id"])(section)
        self.assertEqual(section["peer_id"], peer["membership_id"])
        self.assertTrue(section["can_pair"])

    def test_schedule_cards_do_not_use_the_display_label_as_an_account(self):
        people = {
            key: {"name": "Анна", "in_roster": True, "telegram_id": account}
            for key, account in (("a", 3001), ("b", 3002), ("c", 9999), ("d", None))
        }
        cards = [{"key": key} for key in people]
        with self.registry._connection() as db:
            db.execute("BEGIN")
            _attach_memberships(db, "sound", cards, people)
        expected = dict(self.db.execute(
            "SELECT local_name,membership_id FROM memberships WHERE service_id='sound'"
        ))
        self.assertEqual(cards[0]["membership_id"], expected["Аня"])
        self.assertEqual(cards[1]["membership_id"], expected["Анна"])
        self.assertNotIn("membership_id", cards[2])
        self.assertNotIn("membership_id", cards[3])

    def test_unbound_roster_does_not_grant_tasks_to_a_contact_with_the_same_name(self):
        with self.registry._connection() as db:
            db.execute(
                "INSERT INTO service_members(service_id,name,source,tasks_json,updated_at) "
                """VALUES ('sound','Мария','manual','["A"]',CURRENT_TIMESTAMP)"""
            )
            db.execute(
                "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                "VALUES ('sound','D','Мария',9999,1001,CURRENT_TIMESTAMP)"
            )
        people = [p for p in self.registry.readiness_people("sound") if p["name"] == "Мария"]
        self.assertEqual({p["telegram_id"]: p["tasks"] for p in people}, {None: ["A"], 9999: ["D"]})
        from bot.together_approval import _member_keys

        owner = next(p["key"] for p in people if p["telegram_id"] is None)
        for ordered in (people, people[::-1]):
            self.assertEqual(_member_keys(self.registry, "sound", ordered)["Мария"], owner)
        self.assertEqual(len({p["key"] for p in people}), 2)
        with self.assertRaises(ValueError):
            self.registry.remove_service_member(1001, "sound", "Мария")
        with self.assertRaises(ValueError):
            self.registry.set_service_member_tasks(1001, "sound", "Мария", ["D"])
        self.assertEqual(self.registry.get_responsible_contact("sound", "D", "Мария")["telegram_id"], 9999)

    def test_schedule_does_not_add_a_second_contact_by_label(self):
        with self.registry._connection() as db:
            db.execute(
                "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                "VALUES ('sound','D','Анна',9999,1001,CURRENT_TIMESTAMP)"
            )
        self.registry.ensure_member_contacts("sound", {"D": ["Анна"]})
        self.assertEqual(self.registry.get_responsible_contact("sound", "D", "Анна")["telegram_id"], 9999)

    def test_unverified_link_is_not_offered_as_a_free_pair(self):
        self.registry.set_member_together(1001, "kitchen", "Анна", "sound", "Анна")
        self.db.execute("BEGIN")
        self.db.execute("UPDATE together_links SET valid_to=valid_from,closed_by=opened_by WHERE valid_to IS NULL")
        services = {"sound": ("Звук", True), "kitchen": ("Кухня", True)}
        members = pair_members(self.db, services)
        section = dict(service_id="kitchen", membership_id=self.key, local_name="Анна")
        pair_options(self.db, services, members, members["kitchen", self.key]["user_id"])(section)
        self.assertFalse(section["can_pair"])
        self.assertIsNone(section["peer_id"])

    def test_old_startup_cannot_delete_a_namesake_on_rollback(self):
        import sqlite3
        from contextlib import closing

        with self.registry._connection() as db:
            self.registry._write_contact(db, 1001, "kitchen", "A", "Анна", 9009, "")
        with closing(sqlite3.connect(self.registry.path)) as old:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Incompatible contact migration"):
                old.execute("DELETE FROM responsible_contacts WHERE rowid NOT IN "
                            "(SELECT MAX(rowid) FROM responsible_contacts GROUP BY service_id,task,name)")
            old.rollback()
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM responsible_contacts WHERE service_id='kitchen' AND task='A'"
        ).fetchone()[0], 2)

    def test_confirmation_requires_actual_account_even_when_both_have_the_task(self):
        r = self.registry
        day = "2027-01-03"
        with r._connection() as db:
            r._write_contact(db, 1001, "kitchen", "A", "Анна", 9009, "")
        slots = {day: {"A": ["Анна · 3001"]}}
        r.save_schedule_draft("kitchen", "2027-01", run_id=None, dates=[day],
                              tasks=[{"name": "A"}], slots=slots, last_served={})
        r.approve_schedule_plan(1001, "kitchen", "2027-01", slots, chat_id=None, message_id=None)
        self.assertIsNone(r.contact_name_among("kitchen", "A", ["Анна"], 9009, event_date=day))
        self.assertEqual(r.contact_name_among("kitchen", "A", ["Анна"], 3001, event_date=day), "Анна")
        with self.assertRaises(PermissionError):
            r.set_confirmation("kitchen", day, "A", 9009, "confirmed")
        self.assertEqual(r.set_confirmation("kitchen", day, "A", 3001, "confirmed"), ("Анна", True))

    def test_bare_approved_name_is_not_proof_after_namesake_joins(self):
        r = self.registry
        day = "2027-01-03"
        slots = {day: {"A": ["Анна"]}}
        r.save_schedule_draft("kitchen", "2027-01", run_id=None, dates=[day],
                              tasks=[{"name": "A"}], slots=slots, last_served={})
        r.approve_schedule_plan(1001, "kitchen", "2027-01", slots, chat_id=None, message_id=None)
        with r._connection() as db:
            r._write_contact(db, 1001, "kitchen", "A", "Анна", 9009, "")
        for account in (3001, 9009):
            with self.assertRaises(PermissionError):
                r.set_confirmation("kitchen", day, "A", account, "confirmed")

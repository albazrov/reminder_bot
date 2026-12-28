import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot.identity_catalog import backfill_catalog, create_catalog
from bot.service_registry import ServiceRegistry
from bot.team_directory import compare_rosters, team_card


class TeamFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.db = self.registry._connect()
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN IMMEDIATE")
        create_catalog(self.db)
        self.db.execute(
            "INSERT INTO service_admins(service_id,telegram_id,created_by,created_at) "
            "VALUES ('kitchen',2001,1001,CURRENT_TIMESTAMP)"
        )
        for service, name, account in [
            ("kitchen", "Анна", 3001), ("sound", "Аня", 3001), ("sound", "Анна", 3002),
        ]:
            self.db.execute(
                "INSERT INTO service_members(service_id,name,telegram_id,source,tasks_json,week_tasks_json,updated_at) "
                "VALUES (?,?,?,'manual',?,?,CURRENT_TIMESTAMP)",
                (service, name, account, json.dumps(["A", "B"]), json.dumps(["C"])),
            )
        for service in ("sound", "kitchen"):
            for pos, task in enumerate("ABCD", 100):
                self.db.execute(
                    "INSERT INTO service_tasks(service_id,name,position,enabled,source) VALUES (?,?,?,?,'admin')",
                    (service, task, pos, int(task != "B")),
                )
        for task in "AD":
            self.db.execute(
                "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
                "VALUES ('kitchen',?,'Анна',3001,1001,CURRENT_TIMESTAMP)", (task,),
            )
        backfill_catalog(self.db)
        self.key = self.db.execute(
            "SELECT membership_id FROM memberships WHERE service_id='kitchen'"
        ).fetchone()[0]

    def card(self, actor, service, key):
        return team_card(self.registry, self.db, actor, service, key, "2027-01")


class TeamDirectoryTest(TeamFixture, unittest.TestCase):
    def test_scoped_card_and_legacy_parity(self):
        card = self.card(2001, "kitchen", self.key)
        self.assertEqual(len(card["memberships"]), 1)
        self.assertEqual([list(item) for item in card["other_services"]], [["name", "dates", "days"]])
        actual = [t["name"] for t in card["memberships"][0]["tasks"]]
        self.assertEqual(actual, ["A", "D"])
        self.assertEqual(actual, self.registry.readiness_people("kitchen", connection=self.db)[0]["tasks"])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM membership_issues WHERE membership_id=? AND origin='same_week'", (self.key,),
        ).fetchone()[0], 1)
        before = self.db.total_changes
        backfill_catalog(self.db)
        self.assertEqual(self.db.total_changes, before)

    def test_scope_and_revocation(self):
        full = self.card(1001, "kitchen", self.key)
        self.assertEqual({m["local_name"] for m in full["memberships"]}, {"Анна", "Аня"})
        self.assertEqual(len(full["memberships"]), 2)
        foreign = next(m for m in full["memberships"] if m["service_id"] == "sound")
        with self.assertRaises(PermissionError):
            self.card(2001, "kitchen", foreign["membership_id"])
        with self.assertRaises(PermissionError):
            self.card(2001, "sound", foreign["membership_id"])
        self.db.execute("DELETE FROM service_admins WHERE telegram_id=2001")
        with self.assertRaises(PermissionError):
            self.card(2001, "kitchen", self.key)

    def test_cross_service_write_rejected_and_removed_tasks_retired(self):
        issue = self.db.execute("SELECT issue_id FROM issues WHERE service_id='sound' AND name='A'").fetchone()[0]
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO membership_issues VALUES ('kitchen',?,?,'roster')", (self.key, issue))
        self.db.execute("DELETE FROM responsible_contacts WHERE service_id='kitchen'")
        self.db.execute("UPDATE service_members SET tasks_json='[]' WHERE service_id='kitchen'")
        backfill_catalog(self.db)
        self.assertEqual(self.card(2001, "kitchen", self.key)["memberships"][0]["tasks"], [])
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_private_workload_counts_dates_not_tasks_and_excludes_replaced_and_draft(self):
        slots = {"2027-01-03": {"A": ["Аня"], "D": ["Аня"]},
                 "2027-01-10": {"A": ["Аня"]}, "2027-01-17": {"A": ["Анна"]}}
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,updated_at) "
            "VALUES ('sound','2027-01',?,'[]',?,?,CURRENT_TIMESTAMP)",
            (json.dumps(list(slots)), json.dumps({"2027-01-24": {"A": ["Аня"]}}), json.dumps(slots)),
        )
        self.db.execute(
            "INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,telegram_id,source,created_at) "
            "VALUES ('sound','2027-01-10','A','Аня','Анна',3002,'admin',CURRENT_TIMESTAMP)"
        )
        card = self.card(2001, "kitchen", self.key)
        summary, = card["other_services"]
        self.assertEqual(summary["dates"], ["2027-01-03"])
        self.assertEqual(summary["days"], 1)
        self.assertEqual(set(summary), {"name", "dates", "days"})

    def test_guest_with_same_name_and_different_account_is_not_counted(self):
        plan = json.dumps({"2027-01-03": {"A": ["Анна"]}})
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,updated_at) "
            "VALUES ('sound','2027-01','[]','[]',?,?,CURRENT_TIMESTAMP)", (plan, plan),
        )
        self.db.execute(
            "INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,telegram_id,source,created_at) "
            "VALUES ('sound','2027-01-03','A','Анна','Аня',9001,'admin',CURRENT_TIMESTAMP)"
        )
        self.assertEqual(self.card(2001, "kitchen", self.key)["other_services"][0]["dates"], [])

    def test_calendar_month_uses_frozen_day_in_adjacent_approved_plan(self):
        day = "2026-12-27"
        plan = json.dumps({day: {"A": ["Аня"]}})
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,"
            "approved_slot_days_json,updated_at) VALUES ('sound','2026-12',?,'[]',?,?,?,CURRENT_TIMESTAMP)",
            (json.dumps([day]), plan, plan, json.dumps({day: {"A": {"Аня": 5}}})),
        )
        self.assertEqual(self.card(2001, "kitchen", self.key)["other_services"][0]["dates"], ["2027-01-01"])

    def test_ambiguous_contact_is_not_reported_as_zero(self):
        self.db.execute(
            "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
            "VALUES ('sound','D','Аня',3002,1001,CURRENT_TIMESTAMP)"
        )
        backfill_catalog(self.db)
        item, = self.card(2001, "kitchen", self.key)["other_services"]
        self.assertIsNone(item["dates"])
        self.assertIsNone(item["days"])

    def test_rebound_entry_hides_other_service_dates_until_review(self):
        slots = json.dumps({"2027-01-03": {"A": ["Анна"]}})
        self.db.execute(
            "INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,updated_at) "
            "VALUES ('sound','2027-01','[]','[]',?,?,CURRENT_TIMESTAMP)", (slots, slots),
        )
        self.registry.bind_service_member(2001, "kitchen", "Анна", 3002, connection=self.db)
        backfill_catalog(self.db)
        key, = self.db.execute(
            "SELECT membership_id FROM memberships WHERE service_id='kitchen' AND state='active'"
        ).fetchone()
        item, = self.card(2001, "kitchen", key)["other_services"]
        self.assertIsNone(item["dates"])
        self.assertIsNone(item["days"])

        self.db.execute(
            "UPDATE identity_review SET resolved_at=CURRENT_TIMESTAMP WHERE reason='account_changed' AND source_id IN "
            "(SELECT source_id FROM identity_sources WHERE membership_id=? AND retired_at IS NULL)", (key,),
        )
        item, = self.card(2001, "kitchen", key)["other_services"]
        self.assertEqual(item["dates"], ["2027-01-03"])
        self.assertEqual(item["days"], 1)

    def test_inactive_roster_excluded_and_no_name_based_link(self):
        self.db.execute("UPDATE service_members SET source='excel', in_list=0 WHERE name='Аня'")
        backfill_catalog(self.db)
        self.assertEqual(self.card(2001, "kitchen", self.key)["other_services"], [])
        self.db.execute("UPDATE service_members SET source='excel', in_list=0 WHERE service_id='kitchen'")
        backfill_catalog(self.db)
        with self.assertRaises(PermissionError):
            self.card(2001, "kitchen", self.key)

    def test_comparison_detects_missing_permission_without_reporting_identities(self):
        self.assertEqual(compare_rosters(self.registry, self.db),
                         {"matched": 3, "different": 0, "unlinked_catalog": 0, "unlinked_legacy": 0})
        self.db.execute("DELETE FROM membership_issues WHERE service_id='kitchen' AND origin='contact'")
        self.assertEqual(compare_rosters(self.registry, self.db)["different"], 1)

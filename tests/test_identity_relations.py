import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from bot.identity_catalog import backfill_catalog, create_catalog
from bot.identity_relations import create_schema, discrepancies, sync
from bot.service_registry import ServiceRegistry


class IdentityRelationsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        registry.initialize(1001, -10001)
        self.db = registry._connect()
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN IMMEDIATE")
        create_catalog(self.db)
        self.db.execute("""CREATE TABLE identity_operations (
            operation_id TEXT PRIMARY KEY, actor_telegram_id INTEGER, actor_user_id INTEGER,
            origin TEXT NOT NULL, created_at TEXT NOT NULL)""")
        create_schema(self.db)

    def member(self, service, name, telegram, tasks=()):
        self.db.execute(
            "INSERT INTO service_members(service_id,name,telegram_id,source,in_list,updated_at,tasks_json) "
            "VALUES (?,?,?,'excel',1,'2026-01-02',?)", (service, name, telegram, json.dumps(tasks)),
        )

    def project(self, operation, *, baseline=False):
        self.db.execute(
            "INSERT INTO identity_operations(operation_id,origin,created_at) VALUES (?,'test',?)",
            (operation, datetime.now(timezone.utc).isoformat()),
        )
        backfill_catalog(self.db)
        changes = sync(self.db, operation, baseline=baseline)
        self.assertEqual(discrepancies(self.db), [])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        before = self.db.total_changes
        create_schema(self.db)
        self.assertEqual(sync(self.db, operation), {})
        self.assertEqual(before, self.db.total_changes)
        return changes

    def rows(self, sql, args=()):
        return [tuple(row) for row in self.db.execute(sql, args)]

    def test_intervals_aliases_and_explicit_empty_week_selection(self):
        self.member("sound", "Один", 101, ["звук"])
        self.member("kitchen", "Один", 101)
        self.db.execute("INSERT INTO service_display_names VALUES ('sound','Один','О.')")
        self.db.execute("UPDATE service_tasks SET aliases_json='[\"Сцена\"]' WHERE service_id='sound' AND name='звук'")
        self.project("start", baseline=True)
        self.assertEqual(self.rows(
            "SELECT service_id,short_name,inherit_week_tasks FROM membership_aliases ORDER BY service_id"
        ), [("kitchen", None, 1), ("sound", "О.", 1)])
        self.assertEqual(self.rows(
            "SELECT i.name,a.position FROM issue_aliases a JOIN issues i USING(issue_id) WHERE a.alias='Сцена'"
        ), [("звук", 0)])
        self.db.execute(
            "UPDATE service_members SET day_offset=-3,month_min=1,month_max=3,week_tasks_json='[]' "
            "WHERE service_id='sound'"
        )
        self.assertEqual(discrepancies(self.db), [{"table": "membership_aliases", "different": 1}])
        self.assertEqual(self.project("settings"), {"membership_aliases": 1})
        previous, current = self.rows(
            "SELECT before_json,after_json FROM identity_relation_changes WHERE operation_id='settings'"
        )[0]
        self.assertEqual(json.loads(previous)["inherit_week_tasks"], 1)
        self.assertEqual(json.loads(current)["inherit_week_tasks"], 0)
        self.assertEqual(json.loads(current)["month_max"], 3)
        self.db.execute("UPDATE service_members SET in_list=0 WHERE service_id='sound'")
        self.project("left")
        self.db.execute("UPDATE service_members SET in_list=1 WHERE service_id='sound'")
        self.project("returned")
        for table in ("membership_periods", "membership_issue_periods"):
            self.assertEqual(self.rows(
                f"SELECT opened_by,closed_by FROM {table} WHERE service_id='sound' ORDER BY period_id"
            ), [("start", "left"), ("returned", None)])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "UPDATE membership_issue_periods SET issue_id=(SELECT issue_id FROM issues "
                "WHERE service_id='kitchen' LIMIT 1) WHERE service_id='sound'"
            )

    def test_dependencies_reject_cycle_cross_service_and_invalid_json(self):
        self.db.execute(
            "INSERT INTO service_task_dependencies VALUES ('sound','звук','[\"сборка\"]','preferred')"
        )
        self.project("start")
        self.assertEqual(self.rows(
            "SELECT duty.name,anchor.name,d.dependency_mode FROM issue_dependencies d "
            "JOIN issues duty ON d.issue_id=duty.issue_id JOIN issues anchor ON d.anchor_issue_id=anchor.issue_id"
        ), [("звук", "сборка", "preferred")])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO issue_dependencies SELECT service_id,anchor_issue_id,issue_id,0,NULL "
                "FROM issue_dependencies"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "UPDATE issue_dependencies SET anchor_issue_id=(SELECT issue_id FROM issues "
                "WHERE service_id='kitchen' LIMIT 1)"
            )
        self.db.execute("UPDATE service_task_dependencies SET anchors_json='broken'")
        self.project("invalid")
        self.assertFalse(self.rows("SELECT 1 FROM issue_dependencies"))
        self.assertEqual(self.rows(
            "SELECT reason FROM identity_relation_review WHERE valid_to IS NULL"
        ), [("invalid_dependency",)])

    def test_cross_service_pair_enforced_for_both_sides_and_closed_atomically(self):
        self.member("sound", "Один", 101)
        self.member("kitchen", "Два", 102)
        self.member("sound", "Три", 103)
        self.db.executemany("INSERT INTO member_together VALUES (?,?,?,?,1001,'2026-01-01')", [
            ("sound", "Один", "kitchen", "Два"), ("kitchen", "Два", "sound", "Один"),
        ])
        self.project("start")
        self.assertEqual(self.rows("SELECT count(*) FROM together_links"), [(1,)])
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO together_links(opened_by,valid_from,service_id,membership_id,peer_service_id,"
                "peer_membership_id,user_id,peer_user_id,created_by,created_at) "
                "SELECT 'start','2026',a.service_id,a.membership_id,b.service_id,b.membership_id,"
                "a.user_id,b.user_id,1001,'2026' FROM memberships a,memberships b "
                "WHERE a.local_name='Один' AND b.local_name='Три'"
            )
        self.db.execute("UPDATE service_members SET telegram_id=101 WHERE service_id='kitchen'")
        self.project("same_person")
        self.assertEqual(self.rows("SELECT closed_by FROM together_links"), [("same_person",)])
        self.assertEqual(self.rows(
            "SELECT count(*) FROM identity_relation_review WHERE reason='invalid_pair' AND valid_to IS NULL"
        ), [(2,)])

    def test_votes_preserve_time_ambiguity_and_history_after_unbind_and_withdrawal(self):
        self.member("sound", "Один", 101)
        self.member("kitchen", "Два", 102)
        self.db.execute(
            "INSERT INTO readiness_runs(id,service_id,month,status,poll_id,created_at,options_json) "
            "VALUES (7,'sound','2027-01','open','p','2026-01-01',?)",
            (json.dumps([{"date": "2027-01-03", "task": "звук"}]),),
        )
        self.db.execute(
            "INSERT INTO readiness_answers(run_id,telegram_id,dates_json,answered_at) "
            "VALUES (7,101,'[]','2026-01-01')"
        )
        self.project("start", baseline=True)
        self.assertEqual(self.rows("SELECT user_id,answered_at FROM identity_votes"), [(None, "2026-01-01")])
        self.assertEqual(self.rows(
            "SELECT i.name FROM identity_poll_issues p JOIN issues i USING(service_id,issue_id)"
        ), [("звук",)])
        now = datetime.now(timezone.utc).isoformat()
        choices = json.dumps(["2027-01-03\x1fзвук", "__all_dates_available__"])
        self.db.execute("UPDATE readiness_answers SET answered_at=?,dates_json=?", (now, choices))
        self.db.execute(
            "INSERT INTO replacement_polls(poll_id,service_id,event_date,task,old_name,chat_id,message_id,"
            "deadline,created_at) VALUES ('r','sound','2027-01-03','звук','Имя',-1,2,'2027-01-02','2026-01-01')"
        )
        self.db.execute(
            "INSERT INTO replacement_poll_answers(poll_id,telegram_id,can,answered_at) VALUES ('r',102,0,?)", (now,)
        )
        self.project("vote")
        self.assertEqual(self.rows(
            "SELECT kind,user_id IS NOT NULL,can,answered_at FROM identity_votes ORDER BY kind"
        ), [("readiness", 1, None, now), ("replacement", 0, 0, now)])
        self.assertEqual(self.rows(
            "SELECT choice,issue_id IS NOT NULL FROM identity_vote_choices ORDER BY position"
        ), [("2027-01-03\x1fзвук", 1), ("__all_dates_available__", 0)])
        owner = self.rows("SELECT user_id FROM identity_votes WHERE kind='readiness'")
        self.db.execute("UPDATE service_members SET telegram_id=NULL WHERE service_id='sound'")
        self.project("unbind")
        self.member("sound", "Новый", 101)
        self.project("rebind")
        self.assertEqual(self.rows("SELECT user_id FROM identity_votes WHERE kind='readiness'"), owner)
        self.db.execute("DELETE FROM readiness_answers")
        self.project("withdraw")
        self.assertFalse(self.rows("SELECT 1 FROM identity_vote_choices"))
        self.assertEqual(self.rows(
            "SELECT action FROM identity_relation_changes WHERE relation='identity_votes' AND operation_id='withdraw'"
        ), [("delete",)])

    def test_pair_is_not_transferred_to_different_account_with_the_same_label(self):
        self.member("sound", "Один", 101)
        self.member("kitchen", "Два", 102)
        self.db.executemany("INSERT INTO member_together VALUES (?,?,?,?,1001,'2000-01-01')", [
            ("sound", "Один", "kitchen", "Два"), ("kitchen", "Два", "sound", "Один"),
        ])
        self.project("start", baseline=True)
        self.db.execute("UPDATE service_members SET telegram_id=103 WHERE service_id='kitchen'")
        self.project("rebound")
        self.assertEqual(self.rows("SELECT closed_by FROM together_links"), [("rebound",)])
        self.assertEqual(self.rows(
            "SELECT count(*) FROM identity_relation_review WHERE reason='pair_owner_changed' AND valid_to IS NULL"
        ), [(2,)])

    def test_homonym_short_label_requires_review_and_inactive_settings_are_not_revived(self):
        self.member("sound", "Один", 101)
        self.member("kitchen", "Один", 101)
        self.db.execute(
            "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
            "VALUES ('sound','звук','Один',103,1001,'2026-01-01')"
        )
        self.db.execute("INSERT INTO service_display_names VALUES ('sound','Один','О.')")
        self.project("start", baseline=True)
        self.assertFalse(self.rows("SELECT 1 FROM membership_aliases WHERE short_name IS NOT NULL"))
        self.assertEqual(self.rows(
            "SELECT reason FROM identity_relation_review WHERE valid_to IS NULL"
        ), [("ambiguous_alias",)])
        self.db.execute("DELETE FROM responsible_contacts WHERE telegram_id=103")
        self.project("removed_namesake")
        self.assertFalse(self.rows("SELECT 1 FROM membership_aliases WHERE short_name IS NOT NULL"))
        self.db.execute("UPDATE service_display_names SET short_name='Первый'")
        self.project("confirmed_label")
        self.assertEqual(self.rows("SELECT short_name FROM membership_aliases WHERE service_id='sound'"), [("Первый",)])
        self.db.execute("INSERT INTO user_notification_prefs(service_id,actor_id,enabled) VALUES ('sound',101,1)")
        self.project("prefs")
        self.assertEqual(self.rows("SELECT user_id IS NOT NULL FROM identity_notification_prefs"), [(1,)])
        self.db.execute("UPDATE service_members SET in_list=0 WHERE service_id='sound'")
        self.project("left")
        self.db.execute("UPDATE service_members SET in_list=1 WHERE service_id='sound'")
        self.project("rejoined")
        self.assertEqual(self.rows("SELECT user_id,enabled FROM identity_notification_prefs"), [(None, 1)])

    def test_preferences_do_not_cross_services_or_copy_notification_texts(self):
        self.member("sound", "Один", 101)
        self.project("start")
        self.db.executemany("INSERT INTO user_notification_prefs(service_id,actor_id,enabled) VALUES (?,101,1)",
                            [("sound",), ("kitchen",)])
        self.db.execute(
            "INSERT INTO user_month_summaries(telegram_id,enabled,updated_at) VALUES (101,1,?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.db.execute(
            "INSERT INTO user_reminder_texts(id,actor_id,service_id,task,body) VALUES (99,101,'sound','звук','PRIVATE')"
        )
        self.db.execute(
            "INSERT INTO user_reminder_schedules(text_id,reminder_days,reminder_time,body) VALUES (99,2,'20:00','PRIVATE')"
        )
        self.project("prefs")
        self.assertEqual(self.rows(
            "SELECT service_id,membership_id IS NOT NULL FROM identity_notification_prefs ORDER BY service_id"
        ), [("kitchen", 0), ("sound", 1)])
        self.assertEqual(self.rows("SELECT user_id IS NOT NULL FROM identity_month_summaries"), [(1,)])
        self.assertEqual(self.rows("SELECT reminder_days,reminder_time FROM identity_reminder_rules"), [(2, "20:00")])
        self.assertFalse(self.rows("SELECT 1 FROM identity_relation_changes WHERE after_json LIKE '%PRIVATE%'"))
        self.db.execute("UPDATE identity_notification_prefs SET enabled=0 WHERE service_id='sound'")
        self.assertEqual(discrepancies(self.db), [{"table": "identity_notification_prefs", "different": 1}])

    def test_mid_sync_failure_rolls_back_both_representations_and_audit(self):
        self.project("start")
        self.db.commit()
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.db.execute("""CREATE TRIGGER fail_projection BEFORE INSERT ON identity_relation_changes
                BEGIN SELECT RAISE(ABORT,'test failure'); END""")
            self.member("sound", "Один", 101)
            self.project("failed")
        for table in ("service_members", "membership_periods", "memberships"):
            self.assertFalse(self.rows(f"SELECT 1 FROM {table}"))
        self.assertFalse(self.rows("SELECT 1 FROM identity_operations WHERE operation_id='failed'"))

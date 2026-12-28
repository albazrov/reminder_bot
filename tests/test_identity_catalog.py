import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot.identity_catalog import backfill_catalog, create_catalog
from bot.service_registry import ServiceRegistry


class IdentityCatalogTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.db = self.registry._connect()
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN IMMEDIATE")
        create_catalog(self.db)

    def member(self, service, name, account, *, source="manual", listed=0, username=""):
        self.db.execute(
            "INSERT INTO service_members(service_id, name, telegram_id, username, source, in_list, "
            "day_offset, month_min, month_max, updated_at) VALUES (?,?,?,?,?,?,-2,1,3,'2026-01-01')",
            (service, name, account, username, source, listed),
        )

    def contact(self, service, task, name, account):
        self.db.execute(
            "INSERT INTO responsible_contacts(service_id, task, name, telegram_id, updated_by, updated_at) "
            "VALUES (?,?,?,?,1001,'2026-01-02')", (service, task, name, account),
        )

    def integrity(self):
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_empty_snapshot_and_retry_do_not_claim_admin_or_group_ids(self):
        result = backfill_catalog(self.db)
        self.assertEqual((result["users"], result["user_accounts"], result["identity_review"]), (0, 0, 0))
        self.assertEqual(result["issues"], self.db.execute(
            "SELECT count(*) FROM service_tasks"
        ).fetchone()[0] + self.db.execute(
            "SELECT count(*) FROM services s WHERE NOT EXISTS "
            "(SELECT 1 FROM service_tasks t WHERE t.service_id=s.id)"
        ).fetchone()[0])
        self.assertTrue(self.db.execute("SELECT 1 FROM issues WHERE implicit=1").fetchone())
        before = self.db.total_changes
        create_catalog(self.db)
        self.assertEqual(backfill_catalog(self.db), result)
        self.assertEqual(self.db.total_changes, before)
        self.integrity()

    def test_unlinked_people_namesakes_and_username_are_not_identity_evidence(self):
        self.member("sound", "Анна", None, username="shared")
        self.member("kitchen", "Анна", None, username="shared")
        self.contact("sound", "звук", "Анна", 5001)
        self.contact("sound", "сборка", "Анна", 5002)
        self.member("sound", "Анна Другая", 5003, username="shared")
        counts = backfill_catalog(self.db)
        self.assertEqual((counts["users"], counts["user_accounts"], counts["memberships"]), (5, 3, 5))
        self.assertEqual(self.db.execute(
            "SELECT count(DISTINCT user_id) FROM memberships WHERE local_name='Анна'"
        ).fetchone()[0], 4)
        reviews = list(self.db.execute(
            "SELECT s.source_json, r.reason FROM identity_review r JOIN identity_sources s USING(source_id)"
        ))
        self.assertEqual(sum(row["reason"] == "no_verified_account" for row in reviews), 2)
        self.assertEqual(sum(row["reason"] == "ambiguous_local_name" for row in reviews), 3)
        self.assertTrue(all(json.loads(row["source_json"])["name"] == "Анна" for row in reviews))
        self.db.execute("UPDATE identity_review SET resolved_at=CURRENT_TIMESTAMP")
        before = self.db.total_changes
        self.assertEqual(backfill_catalog(self.db), counts)
        self.assertEqual(self.db.total_changes, before)
        self.assertIsNone(self.db.execute("SELECT 1 FROM identity_review WHERE resolved_at IS NULL").fetchone())
        self.integrity()

    def test_account_shared_across_services_has_separate_memberships_and_no_new_permissions(self):
        self.member("sound", "Петрова", 5001)
        self.member("kitchen", "Сидорова", 5001)
        self.contact("sound", "звук", "Петрова", 5001)
        self.contact("sound", "сборка", "Аня", 5001)
        self.member("sound", "Ушедший", 5002, source="excel")
        self.contact("sound", "сборка", "Ушедший", 5002)
        before = self.db.execute("SELECT * FROM responsible_contacts").fetchall()
        counts = backfill_catalog(self.db)
        self.assertEqual((counts["users"], counts["user_accounts"], counts["memberships"]), (2, 2, 3))
        rows = list(self.db.execute(
            "SELECT m.* FROM memberships m JOIN user_accounts a USING(user_id) WHERE a.external_id='5001'"
        ))
        self.assertEqual({row["service_id"] for row in rows}, {"sound", "kitchen"})
        self.assertEqual(len({row["user_id"] for row in rows}), 1)
        self.assertEqual(len({row["membership_id"] for row in rows}), 2)
        self.assertTrue(all((row["day_offset"], row["month_min"], row["month_max"]) == (-2, 1, 3)
                            for row in rows))
        self.assertEqual(self.db.execute(
            "SELECT state FROM memberships WHERE local_name='Ушедший'"
        ).fetchone()[0], "inactive")
        self.assertEqual(self.db.execute("SELECT * FROM responsible_contacts").fetchall(), before)
        self.assertIsNone(self.db.execute("SELECT 1 FROM service_admins WHERE telegram_id=5001").fetchone())
        self.integrity()

    def test_historical_and_disabled_tasks_keep_service_scope_and_raw_snapshots(self):
        self.db.execute("UPDATE service_tasks SET enabled=0 WHERE service_id='sound' AND name='звук'")
        for service in ("sound", "kitchen"):
            self.db.execute(
                "INSERT INTO schedule_plans(service_id, month, dates_json, tasks_json, slots_json, "
                "approved_json, baseline_json, updated_at) VALUES (?, '2027-01', '[]', ?, ?, ?, ?, '2026-12-25')",
                (service, json.dumps([{"name": "Старая"}]), json.dumps({"2027-01-03": {"Старая": []}}),
                 json.dumps({"2027-01-03": {"Старая": ["Гость"]}}),
                 json.dumps({"last_telegram": {"slots": {"2027-01-03": {"Ещё старее": []}}}})),
            )
        self.db.execute(
            "INSERT INTO service_replacement_history(service_id, event_date, task, old_name, new_name, "
            "telegram_id, username, source, created_at) "
            "VALUES ('sound','2026-12-31','Ночное дежурство','Гость','Другой',9002,'','poll','2026-12-29')"
        )
        before = list(self.db.execute("SELECT * FROM schedule_plans"))
        counts = backfill_catalog(self.db)
        self.assertEqual(counts["user_accounts"], 0)
        self.assertEqual(self.db.execute(
            "SELECT state FROM issues WHERE service_id='sound' AND name='звук'"
        ).fetchone()[0], "disabled")
        self.assertEqual(self.db.execute(
            "SELECT count(DISTINCT issue_id) FROM issues WHERE name='Старая' AND state='historical'"
        ).fetchone()[0], 2)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM issues WHERE state='historical'"
        ).fetchone()[0], 5)
        self.assertEqual(list(self.db.execute("SELECT * FROM schedule_plans")), before)
        self.assertEqual(backfill_catalog(self.db), counts)
        self.integrity()

    def test_old_reports_and_pending_bindings_supply_tasks_only(self):
        self.db.execute(
            "INSERT INTO username_bindings(service_id,name,task,username,tasks_json,actor_id,created_at) "
            "VALUES ('sound','Гость','Монтаж','guest',?,1001,'2026-01-02')",
            (json.dumps(["Подготовка"]),),
        )
        for day, report in (
            ("2026-01-04", {"Сцена": ["Гость"], "Начало": {"is_informational": True, "names": ["9:00"]}}),
            ("2026-01-11#range", {"2026-01-10": {"Свет": {"names": ["Гость"]}}}),
        ):
            self.db.execute(
                "INSERT INTO admin_report_messages(service_id,event_date,admin_id,message_id,assignments_json,"
                "updated_at) VALUES ('sound',?,1001,42,?,'2026-01-02')", (day, json.dumps(report)),
            )
        counts = backfill_catalog(self.db)
        self.assertEqual((counts["users"], counts["user_accounts"], counts["memberships"]), (0, 0, 0))
        self.assertEqual({row[0] for row in self.db.execute(
            "SELECT name FROM issues WHERE service_id='sound' AND state='historical'"
        )}, {"Монтаж", "Подготовка", "Сцена", "Свет"})
        self.assertEqual(backfill_catalog(self.db), counts)
        self.integrity()

    def test_rollback_includes_catalog_and_retry_after_failed_population(self):
        self.member("sound", "Тест", 501)
        self.db.execute("SAVEPOINT before_backfill")
        self.db.execute(
            "CREATE TEMP TRIGGER fail_member BEFORE INSERT ON memberships BEGIN "
            "SELECT RAISE(ABORT, 'stop'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "stop"):
            backfill_catalog(self.db)
        self.assertTrue(self.db.in_transaction)
        self.db.execute("ROLLBACK TO before_backfill")
        self.assertIsNone(self.db.execute("SELECT 1 FROM users").fetchone())
        self.assertEqual(backfill_catalog(self.db)["memberships"], 1)
        self.db.rollback()
        self.assertIsNone(self.db.execute("SELECT 1 FROM service_members WHERE telegram_id=501").fetchone())
        with self.assertRaises(sqlite3.ProgrammingError):
            create_catalog(self.db)
        self.db.execute("PRAGMA foreign_keys=OFF")
        self.db.execute("BEGIN")
        with self.assertRaises(sqlite3.ProgrammingError):
            backfill_catalog(self.db)

    def test_account_rebind_does_not_inherit_the_first_users_history(self):
        self.member("sound", "Анна", 5001)
        backfill_catalog(self.db)
        self.db.execute("UPDATE service_members SET telegram_id=NULL WHERE service_id='sound'")
        backfill_catalog(self.db)
        self.assertIsNone(self.db.execute("SELECT 1 FROM user_accounts WHERE valid_to IS NULL").fetchone())
        self.db.execute("UPDATE service_members SET telegram_id=5001 WHERE service_id='sound'")
        counts = backfill_catalog(self.db)
        rows = list(self.db.execute(
            "SELECT user_id, account_id, membership_id, source_version FROM identity_sources "
            "WHERE source_table='service_members' ORDER BY source_id"
        ))
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row["user_id"] for row in rows}), 3)
        self.assertEqual(len({row["source_version"] for row in rows}), 3)
        self.assertNotEqual(rows[0]["account_id"], rows[-1]["account_id"])
        self.assertEqual(self.db.execute(
            "SELECT account_id FROM user_accounts WHERE valid_to IS NULL"
        ).fetchone()[0], rows[-1]["account_id"])
        self.assertEqual(self.db.execute(
            "SELECT membership_id FROM memberships WHERE state='active'"
        ).fetchone()[0], rows[-1]["membership_id"])
        self.assertEqual(backfill_catalog(self.db), counts)
        self.integrity()

    def test_ordinary_edits_keep_unresolved_identity_changes_on_the_current_source(self):
        from bot.team_changes import editable_card

        self.member("sound", "Анна", 5001)
        self.member("sound", "Иван", None, source="excel")
        backfill_catalog(self.db)
        self.db.execute("UPDATE service_members SET telegram_id=5002 WHERE name='Анна'")
        self.db.execute("UPDATE service_members SET in_list=1 WHERE name='Иван'")
        backfill_catalog(self.db)
        keys = dict(self.db.execute(
            "SELECT local_name, membership_id FROM memberships WHERE state='active'"
        ))

        def revision(name):
            card = editable_card(self.registry, self.db, 1001, "sound", keys[name], "2027-01")
            return card["memberships"][0]["revision"]

        for day in (0, 1):
            for name in keys:
                self.assertIsNone(revision(name))
                self.registry.set_service_member_day(1001, "sound", name, day, connection=self.db)
            backfill_catalog(self.db)
            self.assertEqual({tuple(row) for row in self.db.execute(
                "SELECT x.membership_id, r.reason FROM identity_sources x JOIN identity_review r USING(source_id) "
                "WHERE x.retired_at IS NULL AND r.resolved_at IS NULL AND r.reason!='no_verified_account'"
            )}, {
                (keys["Анна"], "account_changed"), (keys["Иван"], "unverified_rejoin"),
            })
        before = self.db.total_changes
        backfill_catalog(self.db)
        self.assertEqual(self.db.total_changes, before)
        self.db.execute(
            "UPDATE identity_review SET resolved_at=CURRENT_TIMESTAMP "
            "WHERE source_id IN (SELECT source_id FROM identity_sources WHERE retired_at IS NULL)"
        )
        self.db.execute("UPDATE service_members SET month_min=0")
        backfill_catalog(self.db)
        for name in keys:
            self.assertIsNotNone(revision(name))
        self.integrity()

    def test_removed_unlinked_person_does_not_become_a_future_namesake(self):
        self.member("sound", "Анна", None)
        backfill_catalog(self.db)
        self.db.execute("DELETE FROM service_members WHERE service_id='sound'")
        backfill_catalog(self.db)
        self.member("sound", "Анна", None)
        backfill_catalog(self.db)
        rows = list(self.db.execute(
            "SELECT user_id, retired_at FROM identity_sources WHERE source_table='service_members' ORDER BY source_id"
        ))
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["user_id"], rows[1]["user_id"])
        self.assertIsNotNone(rows[0]["retired_at"])
        self.assertIsNone(rows[1]["retired_at"])
        self.integrity()

    def test_returning_unlinked_excel_name_does_not_inherit_the_former_membership(self):
        self.member("sound", "Анна", None, source="excel", listed=1)
        self.member("sound", "Иван", 5001, source="excel", listed=1)
        backfill_catalog(self.db)
        self.db.execute("UPDATE service_members SET in_list=0")
        backfill_catalog(self.db)
        self.db.execute("UPDATE service_members SET in_list=1")
        counts = backfill_catalog(self.db)
        self.assertEqual((counts["users"], counts["memberships"], counts["user_accounts"]), (3, 3, 1))
        old, new = self.db.execute(
            "SELECT membership_id, user_id, state FROM memberships WHERE local_name='Анна' ORDER BY membership_id"
        )
        self.assertNotEqual(old["user_id"], new["user_id"])
        self.assertEqual((old["state"], new["state"]), ("inactive", "active"))
        self.assertEqual(self.db.execute(
            "SELECT s.membership_id FROM identity_sources s JOIN identity_review r USING(source_id) "
            "WHERE r.reason='unverified_rejoin' AND s.retired_at IS NULL"
        ).fetchone()[0], new["membership_id"])
        before = self.db.total_changes
        self.assertEqual(backfill_catalog(self.db), counts)
        self.assertEqual(self.db.total_changes, before)
        self.integrity()

    def test_new_local_label_with_continuous_binding_preserves_ids_and_previous_evidence(self):
        self.member("sound", "Ольга С.", 5001)
        backfill_catalog(self.db)
        self.db.execute("UPDATE service_members SET name='Ольга К.' WHERE service_id='sound'")
        counts = backfill_catalog(self.db)
        self.assertEqual((counts["users"], counts["memberships"], counts["user_accounts"]), (1, 1, 1))
        old, new = self.db.execute(
            "SELECT membership_id, user_id, account_id, source_json, retired_at FROM identity_sources "
            "WHERE source_table='service_members' ORDER BY source_id"
        )
        self.assertEqual(old[:3], new[:3])
        self.assertIsNotNone(old["retired_at"])
        self.assertEqual(json.loads(old["source_json"])["name"], "Ольга С.")
        self.assertEqual(self.db.execute("SELECT local_name FROM memberships").fetchone()[0], "Ольга К.")
        self.assertEqual(backfill_catalog(self.db), counts)
        self.integrity()

    def test_recreated_task_does_not_take_over_a_historical_reference(self):
        self.db.execute(
            "INSERT INTO service_tasks(service_id,name,position,source) VALUES ('sound','Старая',42,'admin')"
        )
        self.db.execute(
            "INSERT INTO max_schedule_publications(service_id,month,signature,assignments_json) "
            "VALUES ('sound','2026-11','test',?)", (json.dumps({"2026-11-15": {"Старая": []}}),),
        )
        backfill_catalog(self.db)
        self.db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name='Старая'")
        backfill_catalog(self.db)
        self.db.execute(
            "INSERT INTO service_tasks(service_id,name,position,source) VALUES ('sound','Старая',42,'admin')"
        )
        backfill_catalog(self.db)
        states = dict(self.db.execute("SELECT state, issue_id FROM issues WHERE name='Старая'"))
        self.assertNotEqual(states["historical"], states["active"])
        self.assertEqual(self.db.execute(
            "SELECT issue_id FROM identity_sources WHERE source_table='max_schedule_publications'"
        ).fetchone()[0], states["historical"])
        self.integrity()

    def test_snapshot_repair_and_reappearance_preserve_previous_crosswalks(self):
        self.member("sound", "Анна", 5001)
        self.db.execute("UPDATE service_members SET tasks_json='invalid'")
        backfill_catalog(self.db)
        self.db.execute("UPDATE service_members SET tasks_json=?", (json.dumps(["Пульт"]),))
        backfill_catalog(self.db)
        self.assertIsNotNone(self.db.execute(
            "SELECT s.retired_at FROM identity_sources s JOIN identity_review r USING(source_id) "
            "WHERE r.reason='invalid_task_snapshot'"
        ).fetchone()[0])
        self.db.execute("UPDATE service_members SET tasks_json='[]'")
        backfill_catalog(self.db)
        self.db.execute(
            "INSERT INTO service_tasks(service_id,name,position,source) VALUES ('sound','Пульт',42,'admin')"
        )
        self.db.execute("UPDATE service_members SET tasks_json=?", (json.dumps(["Пульт"]),))
        counts = backfill_catalog(self.db)
        old, new = self.db.execute(
            "SELECT s.issue_id, s.retired_at, i.state FROM identity_sources s JOIN issues i USING(issue_id) "
            "WHERE s.source_table='service_members' AND i.name='Пульт' ORDER BY s.source_id"
        )
        self.assertNotEqual(old["issue_id"], new["issue_id"])
        self.assertEqual((old["state"], new["state"]), ("historical", "active"))
        self.assertIsNotNone(old["retired_at"])
        self.assertIsNone(new["retired_at"])
        before = self.db.total_changes
        self.assertEqual(backfill_catalog(self.db), counts)
        self.assertEqual(self.db.total_changes, before)
        self.integrity()

    def test_restore_keeps_ids_across_restart_and_new_source_revisions(self):
        self.member("sound", "Анна", 5001, source="excel", listed=1)
        counts = backfill_catalog(self.db)
        before = self.db.execute(
            "SELECT user_id, membership_id, account_id FROM identity_sources WHERE source_table='service_members'"
        ).fetchone()
        issue = self.db.execute("SELECT issue_id FROM issues WHERE service_id='sound' AND name='звук'").fetchone()[0]
        self.db.commit()
        restored = sqlite3.connect(":memory:")
        self.addCleanup(restored.close)
        restored.row_factory = sqlite3.Row
        self.db.backup(restored)
        restored.execute("PRAGMA foreign_keys=ON")
        restored.execute("BEGIN IMMEDIATE")
        create_catalog(restored)
        self.assertEqual(backfill_catalog(restored), counts)
        self.assertEqual(restored.total_changes, 0)
        restored.execute("UPDATE service_members SET in_list=0 WHERE service_id='sound'")
        restored.execute("UPDATE service_tasks SET enabled=0 WHERE service_id='sound' AND name='звук'")
        backfill_catalog(restored)
        self.assertEqual(restored.execute(
            "SELECT user_id, membership_id, account_id FROM identity_sources "
            "WHERE source_table='service_members' AND retired_at IS NULL"
        ).fetchone(), before)
        self.assertEqual(restored.execute(
            "SELECT state FROM memberships WHERE membership_id=?", (before["membership_id"],),
        ).fetchone()[0], "inactive")
        self.assertEqual(restored.execute("SELECT state FROM issues WHERE issue_id=?", (issue,)).fetchone()[0],
                         "disabled")
        self.assertEqual(restored.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_constraints_protect_service_scope_account_owner_and_active_bindings(self):
        self.member("sound", "Анна", 5001)
        self.member("kitchen", "Борис", 5002)
        backfill_catalog(self.db)
        sound = self.db.execute(
            "SELECT * FROM identity_sources WHERE source_table='service_members' AND service_id='sound'"
        ).fetchone()
        other = self.db.execute(
            "SELECT * FROM identity_sources WHERE source_table='service_members' AND service_id='kitchen'"
        ).fetchone()
        wrong_issue = self.db.execute("SELECT issue_id FROM issues WHERE service_id='kitchen'").fetchone()[0]
        for field, value in (("issue_id", wrong_issue), ("account_id", other["account_id"]),
                             ("membership_id", other["membership_id"]), ("user_id", other["user_id"])):
            with self.subTest(field=field), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(f"UPDATE identity_sources SET {field}=? WHERE source_id=?",
                                (value, sound["source_id"]))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "UPDATE identity_sources SET membership_id=NULL, user_id=?, account_id=? WHERE source_id=?",
                (other["user_id"], other["account_id"], sound["source_id"]),
            )
        for value in ("5001", "05001", "0", "alice"):
            with self.subTest(value=value), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(
                    "INSERT INTO user_accounts(user_id, provider, external_id, verification_source) "
                    "VALUES (?, 'telegram', ?, 'test')", (other["user_id"], value),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO memberships(service_id, user_id, local_name, state) VALUES ('sound', ?, 'Б', 'active')",
                (sound["user_id"],),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM users WHERE user_id=?", (sound["user_id"],))
        self.integrity()

    def test_bad_snapshot_and_orphaned_history_are_reviewable_without_fabricated_service(self):
        self.member("sound", "Анна", 501)
        self.db.execute("UPDATE service_members SET tasks_json='invalid'")
        self.db.execute(
            "INSERT INTO service_replacement_history(service_id, event_date, task, old_name, new_name, "
            "username, source, created_at) VALUES ('former','2026-11-01','Пульт','А','Б','','admin','2026-10-15')"
        )
        backfill_catalog(self.db)
        self.assertEqual({row[0] for row in self.db.execute("SELECT reason FROM identity_review")},
                         {"invalid_task_snapshot", "unknown_service"})
        self.assertIsNone(self.db.execute("SELECT 1 FROM services WHERE id='former'").fetchone())
        self.assertEqual(self.db.execute("SELECT tasks_json FROM service_members").fetchone()[0], "invalid")
        self.db.execute(
            "INSERT INTO services(id,name,aliases_json,assignment_layout) VALUES ('former','Пульт','[]','single')"
        )
        backfill_catalog(self.db)
        self.assertIsNone(self.db.execute(
            "SELECT issue_id FROM identity_sources WHERE source_table='service_replacement_history' "
            "AND retired_at IS NULL"
        ).fetchone()[0])
        self.integrity()

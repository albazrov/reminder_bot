"""Fresh and released registries must keep exactly the same assignment evidence."""
import asyncio
import json
import logging
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import db_preflight, identity_plans, identity_rehearsal, identity_relations, identity_sync
from bot.schedule_plan import publish
from bot.service_registry import ServiceRegistry, StaleDraftRefresh


DAY = "2027-01-03"
MONTH = "2027-01"
OLD_KEY = "version_id, source_day, task_name, position"
NEW_KEY = "version_id, source_day, issue_id, position"


class AssignmentKeysTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        self.registry.initialize(1001, -10001)
        self.slots = {DAY: {"звук": ["А"], "Вне справочника": ["Б", "Б"], "Ещё задача": []}}
        slots = json.dumps(self.slots)
        with self.registry._connection() as db:
            db.execute("""
                INSERT INTO service_member_exclusions(rowid,service_id,name,created_at)
                VALUES(317,'sound','А','2025-01-01')
            """)
            db.execute("""
                INSERT INTO schedule_plans(service_id,month,dates_json,tasks_json,slots_json,approved_json,
                    approved_tasks_json,approved_at,updated_at)
                VALUES('sound',?,?,'["звук"]',?,?,'["звук"]','2026-12-01','2026-12-01')
            """, (MONTH, json.dumps([DAY]), slots, slots))
            db.execute("""
                INSERT INTO service_replacements(service_id,event_date,task,old_name,new_name,source,
                    created_by,created_at,source_sunday,revision)
                VALUES('sound',?,'звук','А','В','admin',1001,'2026-12-02',?,1)
            """, (DAY, DAY))
            db.execute("INSERT INTO user_reminder_texts(id,actor_id,service_id,task) "
                       "VALUES (27,771,'sound','Вне справочника')")
            db.execute("INSERT INTO user_reminder_schedules(id,text_id,reminder_days,reminder_time) "
                       "VALUES (31,27,1,'10:10')")
            db.execute("INSERT INTO user_reminder_deliveries VALUES (31,?,CURRENT_TIMESTAMP)", (DAY,))
            db.execute("UPDATE sqlite_sequence SET seq=750 WHERE name='user_reminder_schedules'")

    def legacy(self):
        def install(db):
            self.assertTrue(identity_sync._install(db))
            identity_sync.sync(db, baseline=True)
            self.assertEqual(identity_rehearsal._projection_checksum(db), identity_sync.LABEL_KEY_CHECKSUM)
            return {}

        ddl = tuple(sql.replace(NEW_KEY, OLD_KEY) for sql in identity_plans._DDL)
        exclusion = (2, """
        service_id TEXT NOT NULL REFERENCES services(id), name TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(service_id,name)""")
        with (patch.object(identity_plans, "_DDL", ddl), patch.object(identity_sync, "prepare", install),
              patch.object(identity_sync.reminder_issues, "create", return_value=None),
              patch.dict(identity_relations._RELATIONS, {"identity_exclusions": exclusion}),
              patch.object(identity_rehearsal, "VERSION", 1),
              patch.object(identity_rehearsal, "_checksum", return_value=identity_rehearsal._PREVIOUS_CATALOG[1])):
            identity_rehearsal._migrate_copy(self.registry)
        with self.registry._connection() as db:
            db.execute("UPDATE schedule_plans SET days_json=?", (json.dumps({DAY: {"А": 1}}),))
        with self.registry._connection() as db:
            db.execute("UPDATE sqlite_sequence SET seq=1000 WHERE name='assignments'")

    @staticmethod
    def rows(db):
        return {table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("assignments", "assignment_changes", "identity_plan_review", "replacements",
                              "plan_versions", "identity_operations", "schedule_plans",
                              "user_reminder_schedules", "user_reminder_deliveries", "delivery_markers")}

    def check_keys(self, db):
        keys = [tuple(row[2] for row in db.execute(f"PRAGMA index_xinfo({index[1]})") if row[5])
                for index in db.execute("PRAGMA index_list(assignments)") if index[2]]
        self.assertIn(tuple(NEW_KEY.split(", ")), keys)
        self.assertNotIn(tuple(OLD_KEY.split(", ")), keys)
        self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual([tuple(r) for r in db.execute(
            "SELECT service_id,exclusion_id,name,created_at,membership_id FROM identity_exclusions"
        )], [("sound", 317, "А", "2025-01-01", None)])
        self.assertEqual(identity_plans.read_slots(db, "sound", MONTH, "approved"), self.slots)
        unknown = db.execute("""
            SELECT DISTINCT i.issue_id FROM assignments a JOIN issues i USING(service_id,issue_id)
            WHERE i.state='historical' AND a.task_name IN ('Вне справочника','Ещё задача')
        """).fetchall()
        self.assertEqual(len(unknown), 2)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Immutable"):
            db.execute("DELETE FROM assignments")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE"):
            self.duplicate(db)

    @staticmethod
    def duplicate(db):
        db.execute("""
            INSERT INTO assignments(version_id,service_id,source_day,starts_on,ends_on,issue_id,task_name,
                                    task_position,position,resolution)
            SELECT version_id,service_id,source_day,starts_on,ends_on,issue_id,'Другая подпись',
                   task_position,position,'empty' FROM assignments ORDER BY assignment_id LIMIT 1
        """)

    def test_fresh_projection_uses_issue_even_for_uncatalogued_vacancies(self):
        identity_rehearsal.prepare_test_catalog(self.registry)
        with closing(self.registry._connect()) as db:
            self.check_keys(db)

    def test_recreated_task_cannot_reuse_a_monthly_draft_or_approval(self):
        registry = self.registry
        task = "Повтор"
        registry.add_service_task(1001, "sound", task)
        identity_rehearsal.prepare_test_catalog(registry)

        def save(day, name):
            slots = {day: {task: [name]}}
            registry.save_schedule_draft(
                "sound", day[:7], run_id=None, dates=[day], tasks=[{"name": task, "needed": 1}],
                slots=slots, last_served={},
            )
            return slots

        def approve(slots):
            registry.approve_schedule_plan(1001, "sound", next(iter(slots))[:7], slots,
                                           chat_id=None, message_id=None)

        approved = save("2027-02-07", "Первый")
        approve(approved)
        pending = save("2027-03-07", "Первый")
        query = "SELECT issue_id FROM service_tasks WHERE service_id='sound' AND name=?"
        with registry._connection() as db:
            original = db.execute(query, (task,)).fetchone()[0]
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (task,))
        registry.add_service_task(1001, "sound", task)
        identity_rehearsal.prepare_test_catalog(registry)
        with closing(registry._connect()) as db:
            current = db.execute(query, (task,)).fetchone()[0]
            self.assertNotEqual(original, current)
            before = self.rows(db)
        for action in (lambda: save("2027-02-07", "Второй"),
                       lambda: approve({"2027-02-07": {task: ["Второй"]}}),
                       lambda: approve(pending)):
            with self.assertRaisesRegex(ValueError, "прежняя задача"):
                action()
            with closing(registry._connect()) as db:
                self.assertEqual(self.rows(db), before)
                self.assertFalse(db.execute("SELECT 1 FROM identity_pending").fetchone())
        bot = AsyncMock()
        with self.assertRaisesRegex(ValueError, "прежняя задача"):
            asyncio.run(publish(bot, registry, {"id": "sound", "group_chat_id": -10001},
                                registry.get_schedule_plan("sound", "2027-03"), 1001,
                                logging.getLogger(__name__), 4096))
        self.assertFalse(bot.mock_calls)
        approve(save("2027-04-04", "Второй"))
        identity_rehearsal.prepare_test_catalog(registry)
        with closing(registry._connect()) as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT source_day, issue_id FROM assignments WHERE task_name=? ORDER BY version_id",
                (task,),
            )], [("2027-02-07", original)] * 2 + [("2027-03-07", original)] + [("2027-04-04", current)] * 2)
            self.assertEqual(identity_plans.discrepancies(db), [])

    def test_task_recreated_during_publish_rolls_back_approval_and_telegram_post(self):
        registry = self.registry
        task = "Повтор"
        month, day = "2027-03", "2027-03-07"
        registry.set_group_chat(1001, "sound", -100555, enabled=True)
        registry.add_service_task(1001, "sound", task)
        identity_rehearsal.prepare_test_catalog(registry)
        approved = {day: {task: ["Первый"]}}
        registry.save_schedule_draft(
            "sound", month, run_id=None, dates=[day], tasks=[{"name": task, "needed": 1}],
            slots=approved, last_served={},
        )
        registry.approve_schedule_plan(1001, "sound", month, approved, chat_id=None, message_id=None)
        plan = registry.set_schedule_slots(1001, "sound", month, {day: {task: ["Второй"]}})
        bot = AsyncMock()

        async def send(*args, **kwargs):
            with registry._connection() as db:
                db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (task,))
            registry.add_service_task(1001, "sound", task)
            return SimpleNamespace(message_id=55)

        bot.send_message.side_effect = send
        with self.assertRaisesRegex(StaleDraftRefresh, "прежняя задача"):
            asyncio.run(publish(bot, registry, registry.get_service("sound"), plan, 1001,
                                logging.getLogger(__name__), 4096))
        bot.send_message.assert_awaited_once()
        bot.delete_message.assert_awaited_once_with(-100555, 55)
        bot.pin_chat_message.assert_not_awaited()
        self.assertEqual(registry.list_schedule_cleanup("sound"), [])
        current = registry.get_schedule_plan("sound", month)
        self.assertEqual(current["approved"], approved)
        self.assertEqual(current["slots"], plan["slots"])
        self.assertFalse(current["message_ids"])
        with closing(registry._connect()) as db:
            self.assertEqual(identity_plans.discrepancies(db), [])

    def test_upgrade_preserves_references_counters_and_recovery_point(self):
        self.legacy()
        with closing(self.registry._connect()) as db:
            before = self.rows(db)
            self.assertTrue(all(before.values()))
            self.assertTrue(db.execute("SELECT 1 FROM replacements WHERE assignment_id IS NOT NULL").fetchone())
        for revision in ("a", "b"):
            identity_rehearsal.prepare_test_catalog(self.registry, revision=revision * 40)
            with closing(self.registry._connect()) as db:
                self.assertEqual(self.rows(db), before)
                self.assertEqual(identity_rehearsal._migration_state(db)[1], (
                    identity_rehearsal._PREVIOUS_CATALOG,
                    (identity_rehearsal.VERSION, identity_rehearsal._checksum()),
                ))
                self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='assignments'").fetchone()[0],
                                 1000)
                self.assertEqual(db.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='user_reminder_schedules'"
                ).fetchone()[0], 750)
                self.check_keys(db)
        bundle, = self.registry.path.parent.glob("before-identity-*/restore")
        checksum = (bundle / db_preflight.CHECKSUM).read_text().strip()
        with closing(sqlite3.connect(bundle / db_preflight.DATABASE)) as db:
            self.assertEqual(identity_rehearsal._projection_checksum(db), identity_sync.LABEL_KEY_CHECKSUM)
            self.assertEqual(identity_rehearsal._migration_state(db)[1], (identity_rehearsal._PREVIOUS_CATALOG,))
        result = identity_rehearsal.rehearse(bundle, environment="test", expected_sha256=checksum)
        self.assertTrue(result["legacy_unchanged"] and result["repeat_unchanged"])

    def test_conflicting_positions_do_not_merge_or_replace_history(self):
        self.legacy()
        with self.registry._connection() as db:
            self.duplicate(db)
            before = self.rows(db)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Неоднозначные позиции"):
            identity_rehearsal.prepare_test_catalog(self.registry)
        with closing(self.registry._connect()) as db:
            self.assertEqual(self.rows(db), before)
            self.assertEqual(identity_rehearsal._projection_checksum(db), identity_sync.LABEL_KEY_CHECKSUM)

    def test_inconsistent_legacy_exclusion_aborts_the_whole_upgrade(self):
        self.legacy()
        with self.registry._connection() as db:
            db.execute("UPDATE identity_exclusions SET created_at='2024-01-01'")
            before = self.rows(db)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Расхождение исключений"):
            identity_rehearsal._migrate_copy(self.registry)
        with closing(self.registry._connect()) as db:
            self.assertEqual(self.rows(db), before)
            self.assertEqual(identity_rehearsal._projection_checksum(db), identity_sync.LABEL_KEY_CHECKSUM)

    def test_old_catalog_requires_exact_checksum_and_schema(self):
        self.legacy()
        with self.registry._connection() as db:
            db.execute("UPDATE identity_migrations SET checksum='unexpected'")
        with self.assertRaises(identity_rehearsal.MigrationError):
            identity_rehearsal._migrate_copy(self.registry)
        with self.registry._connection() as db:
            db.execute("UPDATE identity_migrations SET checksum=?", (identity_rehearsal._PREVIOUS_CATALOG[1],))
            db.execute("DROP INDEX identity_sources_current")
        with self.assertRaises(identity_rehearsal.MigrationError):
            identity_rehearsal._migrate_copy(self.registry)
        with closing(self.registry._connect()) as db:
            self.assertEqual(identity_rehearsal._migration_state(db)[1], (identity_rehearsal._PREVIOUS_CATALOG,))

    def test_explicit_exclusion_owner_is_service_scoped_and_audited(self):
        self.registry.bind_service_member(1001, "sound", "Второй", 779)
        identity_rehearsal.prepare_test_catalog(self.registry)
        with self.registry._connection() as db:
            member = db.execute("SELECT membership_id FROM service_members WHERE telegram_id=779").fetchone()[0]
            row = db.execute(
                "INSERT INTO service_member_exclusions(service_id,name,created_at,membership_id) "
                "VALUES ('sound','Из файла','2026-01-01',?)", (member,),
            ).lastrowid
        with closing(self.registry._connect()) as db:
            record = db.execute(
                "SELECT after_json FROM identity_relation_changes WHERE relation='identity_exclusions' "
                "ORDER BY change_id DESC LIMIT 1"
            ).fetchone()
            payload = json.loads(record[0])
            self.assertEqual((payload["exclusion_id"], payload["membership_id"]), (row, member))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE identity_exclusions SET service_id='kitchen' WHERE exclusion_id=?", (row,))

    def test_interruption_rolls_back_and_unknown_schema_is_rejected(self):
        self.legacy()
        with closing(self.registry._connect()) as db:
            before = self.rows(db)
        upgrade = identity_plans.migrate_assignment_key

        def interrupted(db):
            upgrade(db)
            raise RuntimeError("interrupted")

        with patch.object(identity_plans, "migrate_assignment_key", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                identity_rehearsal._migrate_copy(self.registry)
        with self.registry._connection() as db:
            self.assertEqual(self.rows(db), before)
            self.assertEqual(identity_rehearsal._projection_checksum(db), identity_sync.LABEL_KEY_CHECKSUM)
            db.execute("DROP TRIGGER assignments_no_update")
        with self.assertRaises(identity_sync.ProjectionError):
            identity_rehearsal._migrate_copy(self.registry)

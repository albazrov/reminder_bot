import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot import identity_catalog, identity_plans
from bot.service_registry import ServiceRegistry
from bot.services import task_day_key


DAY = "2027-01-03"
MONTH = "2027-01"


class IdentityPlansTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        registry = ServiceRegistry(Path(directory.name) / "registry.sqlite3")
        registry.initialize(1001, -10001)
        self.db = registry._connect()
        self.addCleanup(self.db.close)
        self.db.execute("BEGIN IMMEDIATE")
        identity_catalog.create_catalog(self.db)
        self.db.execute(
            "CREATE TABLE identity_operations(operation_id TEXT PRIMARY KEY, actor_telegram_id INTEGER, "
            "actor_user_id INTEGER, origin TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        identity_plans.create_schema(self.db)

    def sync(self, operation="import", *, baseline=False):
        identity_catalog.backfill_catalog(self.db)
        self.db.execute(
            "INSERT INTO identity_operations VALUES (?,NULL,NULL,'test',CURRENT_TIMESTAMP)", (operation,),
        )
        identity_plans.sync(self.db, operation, baseline=baseline)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def plan(self, slots, **changes):
        values = {
            "service_id": "sound", "month": MONTH, "dates_json": list(slots),
            "tasks_json": [{"name": "звук"}, {"name": "сборка"}],
            "slots_json": slots, "updated_at": "2021-12-15T00:00:00+00:00", **changes,
        }
        self.db.execute(
            f"INSERT INTO schedule_plans({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
            tuple(json.dumps(v) if k.endswith("_json") else v for k, v in values.items()),
        )

    def member(self, name="Аня", account=7001, offset=2):
        self.db.execute(
            "INSERT INTO service_members(service_id,name,telegram_id,day_offset,source,tasks_json,updated_at) "
            "VALUES ('sound',?,?,?,'manual',?,'2021-12-01')", (name, account, offset, json.dumps(["звук"])),
        )

    def current(self, kind):
        return self.db.execute(
            "SELECT a.* FROM assignments a JOIN plan_heads h USING(version_id) WHERE h.kind=? "
            "ORDER BY a.task_position,a.position", (kind,),
        ).fetchall()

    def test_baseline_keeps_distinct_snapshots_empty_slots_homonyms_and_year_boundary(self):
        self.member()
        draft = {DAY: {"сборка": [], "звук": ["Аня", "Аня"]}, "2027-01-10": {}}
        approved = {DAY: {"звук": ["Аня"], "сборка": ["Аня"]}}
        telegram = {DAY: {"Экс": ["Гость"]}}
        max_slots = {"2026-12-31": {"звук": ["Аня"]}}
        self.plan(
            draft, approved_json=approved, approved_tasks_json=[{"name": "звук"}, {"name": "сборка"}],
            approved_slot_days_json={DAY: {"звук": {"Аня": -3}, "сборка": {"Аня": 1}}},
            served_offsets_json={DAY: {"Аня": 1}}, message_id=23,
            approved_one_off_json=[{"sunday": DAY, "task": "звук", "key": "Аня", "name": "Аня",
                                    "telegram_id": 7001}],
            approved_at="2021-12-20T00:00:00+00:00",
            baseline_json={"slots": {}, "last_telegram": {"slots": telegram, "window": [-4, 1]}},
        )
        self.db.execute(
            "INSERT INTO max_schedule_publications VALUES ('sound',?,'sig',?)", (MONTH, json.dumps(max_slots)),
        )
        before = self.db.execute("SELECT * FROM schedule_plans").fetchone()
        self.sync(baseline=True)
        for kind, slots in {"draft": draft, "approved": approved, "telegram": telegram, "max": max_slots}.items():
            self.assertEqual(identity_plans.read_slots(self.db, "sound", MONTH, kind), slots)
        self.assertEqual(self.db.execute("SELECT * FROM schedule_plans").fetchone(), before)
        self.assertIsNone(self.db.execute("SELECT 1 FROM assignment_changes").fetchone())
        self.assertEqual(len({r["user_id"] for r in self.current("draft")}), 3)
        self.assertEqual(self.current("draft")[-1]["resolution"], "empty")
        sound, other = self.current("approved")
        self.assertEqual((sound["starts_on"], other["starts_on"]), ("2026-12-31", "2027-01-04"))
        self.assertEqual((sound["resolution"], sound["membership_id"]), ("review", None))
        self.assertNotEqual(sound["user_id"], identity_plans.account_owner(self.db, "sound", 7001)[0])
        last, = self.current("telegram")
        self.assertEqual((last["starts_on"], last["ends_on"]), ("2026-12-30", "2027-01-04"))
        self.assertIsNone(self.current("max")[0]["sunday"])
        self.assertEqual(identity_plans.discrepancies(self.db), [])
        before = self.db.total_changes
        identity_plans.create_schema(self.db)
        identity_catalog.backfill_catalog(self.db)
        identity_plans.sync(self.db, "import", baseline=True)
        self.assertEqual(self.db.total_changes, before)

    def test_flexible_window_fixed_day_overrides_and_accepted_exception(self):
        tasks = [{"name": "звук", "window": [-3, 1], "default_day": -3}]
        slots = {DAY: {"звук": ["Гость", "Аня"]}}
        exception = {"task": "звук", "day": DAY, "person": "Аня", "kind": "skill", "telegram_id": 601}
        self.plan(
            slots, tasks_json=tasks, approved_json=slots, approved_tasks_json=tasks,
            approved_slot_days_json={DAY: {"звук": {"Гость": -3, "Аня": 0}}},
            approved_fixed_days_json={DAY: {"звук": {"Аня": 0}}}, approved_exceptions_json=[exception],
            days_json={DAY: {"Аня": -1, task_day_key("Аня", "звук"): 0}},
        )
        self.sync(baseline=True)
        for kind in ("approved", "draft"):
            guest, assigned = self.current(kind)
            self.assertEqual((guest["starts_on"], guest["ends_on"]), ("2026-12-31", "2027-01-04"))
            self.assertEqual((assigned["starts_on"], assigned["ends_on"]), (DAY, DAY))
        self.assertEqual(json.loads(self.current("approved")[1]["exceptions_json"]), [exception])
        self.assertEqual(identity_plans.discrepancies(self.db), [])

    def test_new_owner_must_not_take_over_a_retained_slot_and_history_is_immutable(self):
        self.member()
        self.plan({DAY: {"звук": ["Аня"]}})
        self.sync()
        original, = self.current("draft")
        self.assertEqual(original["resolution"], "verified")
        self.assertEqual(original["starts_on"], "2027-01-05")
        self.db.execute("UPDATE service_members SET telegram_id=7002, day_offset=-1")
        self.db.execute("UPDATE schedule_plans SET days_json=?", (json.dumps({DAY: {"Аня": -4}}),))
        self.sync("edit")
        changed, = self.current("draft")
        self.assertEqual(changed["user_id"], original["user_id"])
        self.assertEqual(changed["starts_on"], "2026-12-30")
        self.assertEqual(tuple(self.db.execute(
            "SELECT action,before_id,after_id FROM assignment_changes WHERE operation_id='edit'"
        ).fetchone()), ("change", original["assignment_id"], changed["assignment_id"]))
        self.db.execute("DELETE FROM schedule_plans")
        self.sync("clear")
        self.assertIsNone(identity_plans.read_slots(self.db, "sound", MONTH, "draft"))
        self.assertEqual(self.db.execute(
            "SELECT action FROM assignment_changes WHERE operation_id='clear'"
        ).fetchone()[0], "remove")
        self.plan({DAY: {"звук": ["Аня"]}})
        self.sync("restore")
        self.assertNotEqual(self.current("draft")[0]["user_id"], original["user_id"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM plans").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM plan_versions").fetchone()[0], 4)
        for statement in (
            "DELETE FROM assignments", "UPDATE plan_versions SET source_json='{}'", "DELETE FROM assignment_changes",
        ):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Immutable"):
                self.db.execute(statement)

    def test_unknown_snapshot_is_preserved_and_transaction_rolls_back_after_insert_failure(self):
        self.plan({DAY: {"звук": ["Гость"]}}, approved_json={DAY: {"звук": "broken"}})
        self.sync(baseline=True)
        self.assertIsNone(identity_plans.read_slots(self.db, "sound", MONTH, "approved"))
        self.assertEqual(identity_plans.discrepancies(self.db)[0]["kind"], "approved")
        self.assertTrue(self.db.execute(
            "SELECT 1 FROM identity_plan_review WHERE reason='invalid_snapshot'"
        ).fetchone())
        self.db.execute("SAVEPOINT edit")
        self.db.execute("UPDATE schedule_plans SET approved_json=slots_json")
        self.assertEqual(identity_plans.discrepancies(self.db)[0]["reason"], "missing_or_stale_version")
        self.db.execute(
            "CREATE TEMP TRIGGER fail_plan BEFORE INSERT ON assignment_changes "
            "BEGIN SELECT RAISE(ABORT,'simulated'); END"
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated"):
            self.sync("failed")
        self.db.execute("ROLLBACK TO edit")
        self.assertEqual(self.db.execute("SELECT count(*) FROM plan_versions").fetchone()[0], 2)
        self.assertIsNone(self.db.execute("SELECT 1 FROM identity_operations WHERE operation_id='failed'").fetchone())
        self.db.execute("UPDATE schedule_plans SET approved_json=slots_json")
        self.sync("repaired")
        self.assertEqual(identity_plans.discrepancies(self.db), [])

    def test_service_scope_rejects_cross_service_task(self):
        self.plan({DAY: {"звук": []}})
        self.sync()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO assignments(version_id,service_id,source_day,starts_on,ends_on,issue_id,task_name,"
                "task_position,position,resolution) SELECT version_id,'sound',?,?,?,"
                "(SELECT issue_id FROM issues WHERE service_id='kitchen' LIMIT 1),'чужая',2,0,'empty' FROM plan_heads",
                (DAY, DAY, DAY),
            )
        self.db.rollback()
        with self.assertRaises(sqlite3.ProgrammingError):
            identity_plans.create_schema(self.db)

    def test_explicit_historical_owner_requires_observed_interval_and_legacy_post_matches_approval(self):
        self.member()
        slots = {DAY: {"звук": ["Бывшая"]}}
        stamp = "2021-12-20T00:00:00+00:00"
        self.plan(
            slots, approved_json=slots, approved_at=stamp, telegram_approved_at=stamp, message_id=42,
            approved_one_off_json=[{"sunday": DAY, "task": "звук", "key": "Бывшая", "name": "До переименования",
                                    "telegram_id": 7001, "date": "2026-12-31"}],
        )
        identity_catalog.backfill_catalog(self.db)
        self.db.execute("UPDATE user_accounts SET valid_from='2021-11-01'")
        self.db.execute("UPDATE identity_sources SET created_at='2021-11-30' WHERE account_id IS NOT NULL")
        self.sync(baseline=True)
        owner = identity_plans.account_owner(self.db, "sound", 7001, stamp)
        self.assertIsNone(identity_plans.account_owner(self.db, "sound", 7001, "2021-10-31"))
        self.assertEqual(identity_plans.account_owner(self.db, "sound", 7001, "2021-11-14"), (owner[0], None))
        for kind in ("approved", "telegram"):
            row, = self.current(kind)
            self.assertEqual((row["user_id"], row["membership_id"]), owner)
            self.assertEqual(row["label"], "До переименования")
            self.assertEqual(row["starts_on"], "2026-12-31")
        self.db.execute("UPDATE service_members SET telegram_id=NULL")
        self.sync("detach")
        self.assertIsNone(identity_plans.account_owner(self.db, "sound", 7001))
        self.assertEqual(identity_plans.account_owner(self.db, "sound", 7001, stamp), owner)
        self.assertEqual(self.current("approved")[0]["user_id"], owner[0])
        self.assertEqual(identity_plans.discrepancies(self.db), [])

    def test_excel_replay_and_unknown_owners_do_not_create_duplicate_versions(self):
        self.member()
        self.db.execute(
            "INSERT INTO responsible_contacts(service_id,task,name,telegram_id,updated_by,updated_at) "
            "VALUES ('sound','звук','Аня',7002,1001,'2021-12-04')"
        )
        self.plan({DAY: {"звук": ["Аня"]}}, source="excel")
        self.sync()
        assignment, = self.current("draft")
        self.assertEqual(assignment["resolution"], "review")
        self.assertIsNone(assignment["membership_id"])
        self.assertEqual(self.db.execute(
            "SELECT reason FROM identity_plan_review WHERE assignment_id=?", (assignment["assignment_id"],)
        ).fetchone()[0], "unknown_owner")
        self.db.execute("UPDATE schedule_plans SET updated_at='2022-01-03T00:00:00+00:00'")
        self.sync("repeat")
        self.assertEqual(self.db.execute("SELECT count(*) FROM plan_versions").fetchone()[0], 1)
        self.assertEqual(identity_plans.discrepancies(self.db), [])

    def test_publication_of_exact_approval_keeps_the_draft_owner_after_unbinding(self):
        self.member()
        self.plan({DAY: {"звук": ["Аня"]}})
        self.sync()
        draft, = self.current("draft")
        self.db.execute("UPDATE service_members SET telegram_id=NULL")
        self.db.execute("UPDATE schedule_plans SET approved_json=slots_json,approved_at=CURRENT_TIMESTAMP,"
                        "approved_slot_days_json=?", (json.dumps({DAY: {"звук": {"Аня": 2}}}),))
        self.sync("approve")
        self.db.execute("UPDATE schedule_plans SET telegram_approved_at=approved_at,message_id=5,"
                        "baseline_json=json_object('slots',json(approved_json),'slot_days',json(approved_slot_days_json))")
        self.sync("publish")
        for kind in ("approved", "telegram"):
            saved, = self.current(kind)
            self.assertEqual(saved["user_id"], draft["user_id"])
            self.assertEqual(saved["starts_on"], "2027-01-05")
        self.assertIsNone(identity_plans.account_owner(self.db, "sound", 7001))
        self.assertEqual(identity_plans.discrepancies(self.db), [])

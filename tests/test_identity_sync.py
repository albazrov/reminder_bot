"""Integration with real registry writers, with no poller or external sends."""
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from bot import db_preflight, identity_sync, identity_rehearsal
from tests import test_schedule_editor as editor


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        fixture = editor.ScheduleEditorTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.registry = fixture.r

    def prepare(self):
        return identity_rehearsal.prepare_test_catalog(self.registry, revision="a" * 40)

    def test_prod_bootstrap_seals_prod_copy_and_restarts_without_replacing_it(self):
        before = self.fixture.stored()
        for revision in ("a" * 40, "b" * 40):
            identity_rehearsal.prepare_catalog(self.registry, environment="prod", revision=revision)
            self.assertEqual(self.fixture.stored(), before)
        sealed, = self.registry.path.parent.glob("before-identity-*/restore")
        checksum = (sealed / db_preflight.CHECKSUM).read_text().strip()
        report = db_preflight.verify(sealed, environment="prod", expected_sha256=checksum)
        self.assertEqual(report["revision"], "a" * 40)
        with self.assertRaises(db_preflight.PreflightError):
            db_preflight.verify(sealed, environment="test", expected_sha256=checksum)
        with closing(sqlite3.connect(sealed / db_preflight.DATABASE)) as copy:
            self.assertFalse(copy.execute("SELECT 1 FROM sqlite_schema WHERE name='identity_projection'").fetchone())

    def test_prod_never_migrates_without_release_identity(self):
        for env in ("prod", "unknown"):
            with self.assertRaises(identity_rehearsal.MigrationError):
                identity_rehearsal.prepare_catalog(self.registry, environment=env, revision=None)
        with self.registry._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='identity_projection'").fetchone())

    def test_bootstrap_preserves_original_and_does_not_duplicate_history(self):
        before = self.fixture.stored()
        self.prepare()
        self.assertEqual(self.fixture.stored(), before)
        root = self.registry.path.parent
        sealed, = root.glob("before-identity-*/restore")
        checksum = (sealed / db_preflight.CHECKSUM).read_text().strip()
        db_preflight.verify(sealed, environment="test", expected_sha256=checksum)
        with closing(sqlite3.connect(sealed / db_preflight.DATABASE)) as copy:
            self.assertFalse(copy.execute("SELECT 1 FROM sqlite_schema WHERE name='plans'").fetchone())
        self.registry.initialize(editor.ADMIN, -10001)
        self.prepare()
        self.assertEqual(list(root.glob("before-identity-*/restore")), [sealed])
        with self.registry._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM plan_versions").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM assignment_changes").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_web_draft_approval_and_recalculation_have_separate_versions(self):
        self.prepare()
        saved = self.fixture.call("save", self.fixture.call(), operations=[self.fixture.replace("C")])
        self.fixture.call("approve", saved, acknowledged_warnings=saved["warnings"])
        self.fixture.draft()
        with self.registry._connection() as db:
            history = [tuple(r) for r in db.execute(
                "SELECT v.kind,o.origin,o.actor_telegram_id FROM plan_versions v "
                "JOIN identity_operations o USING(operation_id) ORDER BY version_id"
            )]
            self.assertIn(("draft", "web_save", editor.ADMIN), history)
            self.assertIn(("approved", "web_approve", editor.ADMIN), history)
            self.assertIn(("draft", "auto", None), history)
            self.assertFalse(db.execute("SELECT * FROM identity_pending").fetchall())
            for stage in identity_sync.STAGES:
                self.assertEqual(stage.discrepancies(db), [])
        self.assertNotEqual(self.fixture.stored()["slots"], self.fixture.stored()["approved"])
        self.prepare()

    def test_startup_restores_manual_roster_membership_without_replacing_identity(self):
        from bot.excel_parser import RosterMember
        from bot.team_api import _execute

        registry = self.registry
        registry.sync_service_rosters({"sound": [RosterMember("Ирина", (editor.OTHER,))]})
        registry.bind_service_member(editor.ADMIN, "sound", "Ирина", 801)
        registry.set_service_member_tasks(editor.ADMIN, "sound", "Ирина", [editor.ROLE])
        registry.add_service_admin(editor.ADMIN, "sound", 802)
        registry.add_service_admin(editor.ADMIN, "kitchen", 803)
        self.prepare()
        # A previous release retained the binding and manual tasks, but
        # closed the membership period as soon as the Excel row disappeared.
        with registry._connection() as db:
            db.execute("UPDATE service_members SET in_list=0 WHERE service_id='sound' AND name='Ирина'")
        with registry._connection() as db:
            member, user = db.execute(
                "SELECT membership_id,user_id FROM memberships WHERE local_name='Ирина' AND state='inactive'"
            ).fetchone()
            journal = db.execute("SELECT * FROM identity_migrations").fetchall()
        for _ in range(2):
            registry.initialize(editor.ADMIN, -10001)
            self.assertEqual(self.prepare()["different"], 0)
            with registry._connection() as db:
                self.assertEqual(db.execute("SELECT * FROM identity_migrations").fetchall(), journal)
                self.assertEqual([tuple(r) for r in db.execute(
                    "SELECT membership_id,user_id,state FROM memberships WHERE local_name='Ирина'"
                )], [(member, user, "active")])
                self.assertEqual([r[0] for r in db.execute(
                    "SELECT valid_to IS NULL FROM membership_periods WHERE membership_id=? ORDER BY period_id",
                    (member,),
                )], [0, 1])
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        payload = {"action": "load", "membership_id": member}
        section, = _execute(registry, 802, "sound", editor.MONTH, payload)["memberships"]
        self.assertEqual([t["name"] for t in section["tasks"]], [editor.ROLE])
        self.assertIsNotNone(section["revision"])
        for actor in (801, 803):
            with self.assertRaises(PermissionError):
                _execute(registry, actor, "sound", editor.MONTH, payload)

    def test_projection_failure_rolls_back_old_and_new_writes(self):
        self.prepare()
        before = self.fixture.stored()
        with patch.object(identity_sync.identity_plans, "sync", side_effect=RuntimeError("fail")):
            with self.assertRaises(RuntimeError):
                self.fixture.call("save", self.fixture.call(), operations=[self.fixture.replace("C")])
        self.assertEqual(self.fixture.stored(), before)
        with self.registry._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM identity_operations").fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT * FROM identity_pending").fetchall())

    def test_unmigrated_database_keeps_old_behavior(self):
        self.fixture.publish()
        with self.registry._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='identity_operations'").fetchone())

    def test_lost_trigger_blocks_next_start_without_replacing_data(self):
        self.prepare()
        with self.registry._connection() as db:
            db.execute("DROP TRIGGER identity_track_schedule_plans_insert")
        with self.assertRaises(identity_sync.ProjectionError):
            self.prepare()

    def test_old_writer_cannot_commit_unpaired_change(self):
        self.prepare()
        with closing(self.registry._connect()) as db:
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("DELETE FROM schedule_plans")
        self.assertTrue(self.fixture.stored())

    def test_history_is_limited_to_authorized_service_and_month(self):
        self.prepare()
        self.fixture.call("save", self.fixture.call(), operations=[self.fixture.replace("C")])
        history = self.registry.list_assignment_history
        changes = history(editor.ADMIN, "sound", editor.MONTH)
        self.assertTrue(changes)
        self.assertEqual(changes[0]["origin"], "web_save")
        self.assertEqual(history(editor.ADMIN, "sound", "1999-01"), [])
        with self.assertRaises(PermissionError):
            history(998877, "sound", editor.MONTH)

    def test_cancel_keeps_message_reference_without_fabricating_a_snapshot(self):
        self.prepare()
        self.fixture.publish()
        self.registry.cancel_schedule_approval("sound", editor.MONTH)
        self.prepare()
        with self.registry._connection() as db:
            reference = db.execute("SELECT version_id FROM publications WHERE retired_by IS NULL").fetchone()
            self.assertIsNone(reference[0])
            self.assertFalse(db.execute("SELECT 1 FROM plan_heads WHERE kind='telegram'").fetchone())

    def test_manual_day_carries_author_and_origin(self):
        self.prepare()
        self.registry.set_schedule_day(editor.ADMIN, "sound", editor.MONTH, editor.ONE, "A", -1)
        with self.registry._connection() as db:
            row = db.execute("SELECT origin,actor_telegram_id FROM identity_operations "
                             "ORDER BY rowid DESC LIMIT 1").fetchone()
            self.assertEqual(tuple(row), ("manual", editor.ADMIN))

    def test_default_issue_follows_readiness_limits(self):
        self.prepare()
        self.registry.set_readiness_settings(editor.ADMIN, "books", people_needed=2)
        with self.registry._connection() as db:
            row = db.execute("SELECT people_needed FROM issues WHERE service_id='books'").fetchone()
            self.assertEqual(row[0], 2)

    def test_rehearsal_accepts_catalog_only_restore_with_unverified_assignments(self):
        with patch.object(identity_sync, "prepare", return_value={}):
            identity_rehearsal.prepare_test_catalog(self.registry)
        with self.registry._connection() as db:
            count = db.execute("SELECT count(*) FROM users").fetchone()[0]
            db.execute("UPDATE schedule_plans SET slots_json=?",
                       ('{"2027-01-03":{"звук":["Гость без аккаунта"]}}',))
        bundle = self.registry.path.parent / "catalog-copy"
        db_preflight.create(self.registry.path, bundle, environment="test",
                            revision="b" * 40, writers_stopped=True)
        checksum = (bundle / db_preflight.CHECKSUM).read_text().strip()
        result = identity_rehearsal.rehearse(bundle, environment="test", expected_sha256=checksum)
        self.assertGreater(result["catalog"]["users"], count)
        self.assertTrue(result["legacy_unchanged"])

    def test_explicit_reassignment_transfers_verified_owner_to_new_approval(self):
        with self.registry._connection() as db:
            db.execute("DELETE FROM schedule_plans")
        self.prepare()
        self.fixture.draft()
        self.fixture.publish()
        saved = self.fixture.call("create", self.fixture.call())
        saved = self.fixture.call("save", saved, operations=[self.fixture.replace("C")])
        self.registry.bind_service_member(editor.ADMIN, "sound", "A", 777, tasks=[editor.ROLE, editor.OTHER])
        change = dict(self.fixture.replace("A"), person="C")
        saved = self.fixture.call("save", self.fixture.call(), operations=[change])
        self.fixture.call("approve", saved, acknowledged_warnings=saved["warnings"])
        with self.registry._connection() as db:
            owners = dict(db.execute(
                "SELECT kind,telegram_id FROM assignments JOIN plan_heads USING(version_id) "
                "WHERE person_key='A' AND kind IN ('draft','approved')"
            ))
            self.assertEqual(owners, {"draft": 777, "approved": 777})

    def test_draft_reset_uses_current_personal_day_without_rewriting_history(self):
        with self.registry._connection() as db:
            db.execute("DELETE FROM schedule_plans")
        self.prepare()
        self.fixture.draft()
        self.registry.set_service_member_day(editor.ADMIN, "sound", "A", -2)
        for offset in (-1, None):
            self.registry.set_schedule_day(editor.ADMIN, "sound", editor.MONTH, editor.ONE, "A",
                                           offset, task=editor.ROLE)
        with self.registry._connection() as db:
            spans = [row[0] for row in db.execute(
                "SELECT starts_on FROM assignments WHERE person_key='A' ORDER BY version_id"
            )]
            self.assertEqual(spans[-2:], ["2027-01-02", "2027-01-01"])

    def test_change_personal_day_refreshes_draft_without_changing_slots(self):
        with self.registry._connection() as db:
            db.execute("DELETE FROM schedule_plans")
        self.prepare()
        self.fixture.draft()
        self.registry.set_service_member_day(editor.ADMIN, "sound", "A", -2)
        self.fixture.draft()
        with self.registry._connection() as db:
            spans = [row[0] for row in db.execute(
                "SELECT starts_on FROM assignments WHERE person_key='A' ORDER BY version_id"
            )]
            self.assertEqual(spans, ["2027-01-03", "2027-01-01"])
            self.assertEqual(identity_sync.identity_plans.discrepancies(db), [])

    def test_personal_day_follows_verified_account_changes_only_in_the_draft(self):
        from bot import team_binding

        reg = self.registry
        with reg._connection() as db:
            db.execute("DELETE FROM schedule_plans")
        self.prepare()
        self.fixture.draft()
        self.fixture.publish()
        with reg._connection() as db:
            user, member = db.execute(
                "SELECT user_id,membership_id FROM memberships WHERE service_id='sound' AND local_name='A'"
            ).fetchone()
        for account in (777, 778):
            with reg._connection() as db:
                info = team_binding.binding_info(reg, db, editor.ADMIN, member)
            args = reg, editor.ADMIN, member, info["revision"], account, "new_user"
            team_binding.confirm_binding(*args, team_binding.preview_binding(*args)["token"])

        def versions():
            with reg._connection() as db:
                self.assertEqual(identity_sync.identity_plans.discrepancies(db), [])
                return [tuple(row) for row in db.execute(
                    "SELECT v.kind,a.user_id,a.membership_id,a.telegram_id,a.personal_day,a.starts_on "
                    "FROM assignments a JOIN plan_versions v USING(version_id) "
                    "WHERE person_key='A' ORDER BY version_id"
                )]

        initial = versions()
        self.assertIn(("draft", user, member, 111, None, editor.ONE), initial)
        self.assertIn(("approved", user, member, 111, None, editor.ONE), initial)
        reg.set_service_member_day(editor.ADMIN, "sound", "A", -1)
        reg.set_service_member_day(editor.ADMIN, "sound", "A", None)
        expected = versions()
        self.assertEqual(expected[:len(initial)], initial)
        self.assertEqual([row for row in expected[len(initial):] if row[0] == "draft"], [
            ("draft", user, member, 111, -1, "2027-01-02"),
            ("draft", user, member, 111, None, editor.ONE),
        ])
        self.assertTrue(all(row[-1] == editor.ONE for row in expected if row[0] != "draft"))
        # Older builds did not project a day edit after a change of account.
        # Reopening that database must neither fail nor invent an edit by a
        # different actor on the next unrelated write.
        with patch.object(identity_sync.identity_plans, "_days_changed", return_value=False):
            reg.set_service_member_day(editor.ADMIN, "sound", "A", -3)
        self.prepare()
        reg.set_service_member_limit(editor.ADMIN, "sound", "B", (1, 2))
        self.assertEqual(versions(), expected)
        reg.set_service_member_day(editor.ADMIN, "sound", "B", 2)
        expected.append(("draft", user, member, 111, None, editor.ONE))
        self.assertEqual(versions(), expected)
        reg.set_service_member_day(editor.ADMIN, "sound", "A", -2)
        expected.append(("draft", user, member, 111, -2, "2027-01-01"))
        self.assertEqual(versions(), expected)
        with reg._connection() as db:
            db.execute("DELETE FROM configuration_audit WHERE action='team_telegram_bound'")
        reg.set_service_member_day(editor.ADMIN, "sound", "A", -1)
        reg.bind_service_member(editor.ADMIN, "sound", "A", 999, tasks=[editor.ROLE, editor.OTHER])
        reg.set_service_member_day(editor.ADMIN, "sound", "A", 3)
        self.assertEqual(versions(), expected)

    def test_failed_install_retries_do_not_accumulate_private_copies(self):
        earlier = self.registry.path.parent / "before-identity-earlier"
        earlier.mkdir(mode=0o700)
        db_preflight.create(self.registry.path, earlier / "restore", environment="test",
                            revision="b" * 40, writers_stopped=True)
        checksum = (earlier / "restore" / db_preflight.CHECKSUM).read_text().strip()
        migrate = identity_rehearsal._migrate_connection

        def fail_on_disk(db):
            result = migrate(db)
            if db.execute("PRAGMA database_list").fetchone()[2]:
                raise RuntimeError("interrupted")
            return result

        for _ in range(2):
            with patch.object(identity_rehearsal, "_migrate_connection", fail_on_disk):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    self.prepare()
            self.assertEqual(list(self.registry.path.parent.glob("before-identity-*")), [earlier])
            db_preflight.verify(earlier / "restore", environment="test", expected_sha256=checksum)
        self.prepare()
        self.assertEqual(len(list(self.registry.path.parent.glob("before-identity-*/restore"))), 2)
        db_preflight.verify(earlier / "restore", environment="test", expected_sha256=checksum)

    def test_recreated_catalog_task_does_not_repoint_existing_plan(self):
        self.prepare()
        query = ("SELECT contact_id,issue_id FROM responsible_contacts "
                 "WHERE service_id='sound' AND task=? ORDER BY contact_id")
        with self.registry._connection() as db:
            prior = db.execute("SELECT issue_id FROM assignments WHERE task_name=?", (editor.ROLE,)).fetchone()[0]
            contacts = db.execute(query, (editor.ROLE,)).fetchall()
            self.assertTrue(contacts)
            self.assertEqual({row["issue_id"] for row in contacts}, {prior})
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (editor.ROLE,))
        self.prepare()
        with self.assertRaisesRegex(ValueError, "прежней задачи"):
            self.registry.add_service_task(editor.ADMIN, "sound", editor.ROLE)
        with self.registry._connection() as db:
            self.assertEqual(db.execute(query, (editor.ROLE,)).fetchall(), contacts)
            db.execute("DELETE FROM responsible_contacts WHERE service_id='sound' AND task=?", (editor.ROLE,))
        # Only the historical plan still mentions the old task.
        self.registry.add_service_task(editor.ADMIN, "sound", editor.ROLE)
        self.prepare()
        with self.registry._connection() as db:
            self.assertFalse(db.execute(query, (editor.ROLE,)).fetchall())
            fresh = db.execute("SELECT issue_id FROM issues WHERE service_id='sound' AND name=? AND state='active'",
                               (editor.ROLE,)).fetchone()[0]
            self.assertNotEqual(prior, fresh)
            self.assertEqual(db.execute("SELECT DISTINCT issue_id FROM assignments WHERE task_name=?",
                                        (editor.ROLE,)).fetchone()[0], prior)
            self.assertEqual(identity_sync.identity_plans.discrepancies(db), [])

    def test_account_change_carries_contact_id_and_the_original_retired_task(self):
        from bot import team_binding

        self.prepare()
        with self.registry._connection() as db:
            member = db.execute(
                "SELECT membership_id FROM service_members WHERE service_id='sound' AND telegram_id=111"
            ).fetchone()[0]
            contact, issue = db.execute(
                "SELECT contact_id,issue_id FROM responsible_contacts WHERE service_id='sound' AND task=? "
                "AND telegram_id=111", (editor.ROLE,),
            ).fetchone()
            db.execute("DELETE FROM service_tasks WHERE service_id='sound' AND name=?", (editor.ROLE,))
        with self.registry._connection() as db:
            info = team_binding.binding_info(self.registry, db, editor.ADMIN, member)
        args = self.registry, editor.ADMIN, member, info["revision"], 777, "new_user"
        team_binding.confirm_binding(*args, team_binding.preview_binding(*args)["token"])
        self.prepare()
        with self.registry._connection() as db:
            self.assertEqual(tuple(db.execute(
                "SELECT c.issue_id,c.telegram_id,i.state FROM responsible_contacts c JOIN issues i USING(issue_id) "
                "WHERE c.contact_id=?", (contact,),
            ).fetchone()), (issue, 777, "historical"))
        with self.assertRaises(ValueError), self.registry._connection() as db:
            db.execute("UPDATE responsible_contacts SET telegram_id=888 WHERE contact_id=?", (contact,))

    def test_immediate_max_receipt_syncs_without_a_cursor_write(self):
        from datetime import datetime, timezone
        from bot import reminder_journal
        self.prepare()
        with self.registry._connection() as db:
            reminder_journal.enqueue(db, "sound", 42, "2027-01-03", "max", "auto", 12, key="test-max")
        with self.registry._connection() as db:
            self.registry._record_max_receipt(db, "test-max", -123, "mid.1", datetime.now(timezone.utc))
            self.assertFalse(db.in_transaction)
        with self.registry._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM identity_pending").fetchone())
            self.assertTrue(db.execute(
                "SELECT 1 FROM delivery_markers WHERE source_table='max_pending_receipts'"
            ).fetchone())

    def test_interrupted_seal_reuse_requires_matching_database_and_revision(self):
        with closing(self.registry._connect()) as db:
            with identity_rehearsal._control_copy(self.registry, db, "a" * 40):
                pass  # Simulate termination after sealing but before schema installation.
        with patch.object(db_preflight, "create", side_effect=AssertionError):
            with self.assertRaises(identity_rehearsal.MigrationError):
                identity_rehearsal.prepare_test_catalog(self.registry, revision="b" * 40)
            self.prepare()
        self.assertEqual(len(list(self.registry.path.parent.glob("before-identity-*/restore"))), 1)

    def test_changed_source_refuses_prior_seal_and_preserves_it(self):
        with closing(self.registry._connect()) as db:
            with identity_rehearsal._control_copy(self.registry, db, "a" * 40):
                pass
        bundle, = self.registry.path.parent.glob("before-identity-*/restore")
        checksum = (bundle / db_preflight.CHECKSUM).read_text().strip()
        self.fixture.publish()
        for _ in range(2):
            with self.assertRaisesRegex(identity_rehearsal.MigrationError, "не соответствует источнику"):
                self.prepare()
            self.assertEqual(list(self.registry.path.parent.glob("before-identity-*/restore")), [bundle])
            self.assertEqual((bundle / db_preflight.CHECKSUM).read_text().strip(), checksum)
            db_preflight.verify(bundle, environment="test", expected_sha256=checksum)

    def test_interrupted_restore_does_not_create_more_working_copies(self):
        with closing(self.registry._connect()) as db:
            with identity_rehearsal._control_copy(self.registry, db, "a" * 40):
                pass
        root, = self.registry.path.parent.glob("before-identity-*")
        interrupted = root / ".restore-interrupted"
        interrupted.mkdir(mode=0o700)
        with patch.object(db_preflight, "verify") as verify, patch.object(db_preflight, "create") as create:
            for _ in range(2):
                with self.assertRaises(identity_rehearsal.MigrationError):
                    self.prepare()
            verify.assert_not_called()
            create.assert_not_called()
        self.assertEqual(set(root.iterdir()), {root / "restore", root / "source.sha256", interrupted})

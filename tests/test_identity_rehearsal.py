import asyncio
import io
import json
import logging
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bot import db_preflight, identity_rehearsal as migration, reminder_journal
from bot.backup import BackupManager
from bot.service_registry import ServiceRegistry
from tests import test_backup


class RehearsalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        source = self.root / "source"
        source.mkdir(mode=0o700)
        self.db = ServiceRegistry(source / "registry.sqlite3")
        self.db.initialize(101, -222)
        with self.db._connection() as db:
            db.execute("INSERT INTO service_members(service_id,name,telegram_id,source,updated_at) "
                       "VALUES ('assembly','Private Name',123456789,'manual','2026-01-01')")
            db.execute("UPDATE service_members SET tasks_json=?", (json.dumps(["Ведущий"]),))
        self.bundle = self.root / "sealed"
        db_preflight.create(self.db.path, self.bundle, environment="test", revision="1234567",
                            writers_stopped=True)
        self.digest = (self.bundle / db_preflight.CHECKSUM).read_text().strip()

    def test_test_bootstrap_repeats_and_rejects_conflicts_before_writing(self):
        with self.db._connection() as db:
            db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        with self.assertRaises(migration.MigrationError):
            migration.prepare_test_catalog(self.db)
        with self.db._connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='identity_migrations'").fetchall())
            db.execute("DROP TABLE users")
        first = migration.prepare_test_catalog(self.db)
        self.assertEqual(first["matched"], 1)
        self.assertEqual(migration.prepare_test_catalog(self.db), first)

    def run_cli(self, digest):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = migration.main(["--bundle", str(self.bundle), "--expected-sha256", digest,
                                   "--environment", "test"])
        self.assertNotIn("Private Name", stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("123456789", stdout.getvalue() + stderr.getvalue())
        return code, stdout.getvalue()

    def test_isolated_repeat_does_not_change_archive_or_source(self):
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        code, result = self.run_cli(self.digest)
        self.assertEqual(code, 0)
        data = json.loads(result)
        self.assertEqual(data["catalog"]["users"], 1)
        self.assertEqual(data["roster_comparison"]["matched"], 1)
        self.assertEqual(data["roster_comparison"]["different"], 0)
        self.assertTrue(data["repeat_unchanged"] and data["legacy_unchanged"])
        self.assertFalse(data["verified_snapshot"])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_rehearsal_with_snapshot_and_deferred_delivery(self):
        reminder_journal._defer_send(self.db, (
            "PRIVATE_KEY", "sound", 1, "2030-01-06", "auto", 24, None, None, -1234, 55667788,
            "2030-01-06T00:00:00+00:00", "2030-01-06T00:00:01+00:00", "PRIVATE_BODY",
        ))
        work = self.root / "work"
        work.mkdir(mode=0o700)
        test_backup.BackupManagerTest._write_workbook(work / "reminder_bot_current.xlsx")
        manager = BackupManager(
            "test", work, ZoneInfo("Europe/Moscow"), logging.getLogger("test.rehearsal"),
            backup_base=self.root / "rotation", require_mount=False, registry_path=self.db.path,
        )
        snapshot = asyncio.run(manager.create_snapshot("test"))
        bundle = self.root / "complete"
        db_preflight.create(self.db.path, bundle, environment="test", revision="1234567",
                            writers_stopped=True, snapshot=snapshot)
        checksum = (bundle / db_preflight.CHECKSUM).read_text().strip()
        with patch("socket.socket", side_effect=AssertionError("network")):
            result = migration.rehearse(bundle, environment="test", expected_sha256=checksum)
        self.assertTrue(result["verified_snapshot"] and result["verified_receipts"])
        self.assertNotIn("PRIVATE", json.dumps(result))
        db_preflight.verify(bundle, environment="test", expected_sha256=checksum)

    def test_wrong_digest_aborts_before_migration(self):
        with patch.object(migration, "_migrate_copy") as migrate:
            self.assertEqual(self.run_cli("0" * 64), (1, ""))
            migrate.assert_not_called()

    def test_interrupted_migration_is_atomic_and_checksum_drift_blocks_retry(self):
        with patch.object(migration.identity_catalog, "backfill_catalog", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                migration._migrate_copy(self.db)
        with closing(self.db._connect()) as db:
            self.assertFalse(db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('users','identity_migrations')"
            ).fetchall())
        migration._migrate_copy(self.db)
        with patch.object(migration, "_checksum", return_value="0" * 64):
            with self.assertRaises(migration.MigrationError):
                migration._migrate_copy(self.db)

    def test_conflicting_index_or_dropped_constraint_blocks_migration(self):
        with self.db._connection() as db:
            db.execute("CREATE INDEX user_accounts_active ON service_members(name)")
        with self.assertRaises(migration.MigrationError):
            migration._migrate_copy(self.db)
        with self.db._connection() as db:
            db.execute("DROP INDEX user_accounts_active")
        migration._migrate_copy(self.db)
        with self.db._connection() as db:
            db.execute("DROP INDEX user_accounts_active")
        with self.assertRaises(migration.MigrationError):
            migration._migrate_copy(self.db)

    def test_old_autoincrement_sequences_are_protected(self):
        original = migration.identity_catalog.backfill_catalog

        def change(db):
            result = original(db)
            db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('service_reminders',500)")
            return result

        with patch.object(migration.identity_catalog, "backfill_catalog", change):
            with self.assertRaises(migration.MigrationError):
                migration._migrate_copy(self.db)

    def test_rejects_existing_unmanaged_catalog(self):
        with self.db._connection() as db:
            db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        with self.assertRaises(migration.MigrationError):
            migration._migrate_copy(self.db)

    def test_changed_legacy_data_or_missing_mapping_rejects_rehearsal(self):
        original = migration.identity_catalog.backfill_catalog
        for sql in ("UPDATE service_members SET name='Other'", "DELETE FROM identity_sources "
                    "WHERE source_table='service_members'"):
            def change(db):
                counts = original(db)
                db.execute(sql)
                return counts
            with self.subTest(sql=sql), patch.object(migration.identity_catalog, "backfill_catalog", change):
                with self.assertRaises(migration.MigrationError):
                    migration.rehearse(self.bundle, environment="test", expected_sha256=self.digest)

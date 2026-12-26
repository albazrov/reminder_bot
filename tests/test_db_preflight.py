"""Synthetic, offline checks. Never point these tests at a deployed registry."""
import asyncio
import io
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bot import db_preflight as check, reminder_journal
from bot.backup import BackupManager
from bot.service_registry import ServiceRegistry
from tests import test_backup


class PreflightTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir(mode=0o700)
        self.db = self.source / "private%2Fdata.sqlite3"
        self.spool = reminder_journal.receipt_file_path(self.db)
        self.output = self.root / "archive"
        self.registry = ServiceRegistry(self.db)
        self.registry.initialize(101, -222)

    def create(self, **kwargs):
        options = dict(environment="test", revision="1234567", writers_stopped=True)
        return check.create(self.db, self.output, **(options | kwargs))

    def seal(self):
        return {
            p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_mode, check._sha256(p))
            for p in self.source.iterdir()
        }

    def defer(self):
        reminder_journal._defer_send(self.registry, (
            "PRIVATE_KEY", "sound", 1, "2030-01-06", "auto", 24, None, None, -1234, 55667788,
            "2030-01-06T00:00:00+00:00", "2030-01-06T00:00:01+00:00", "PRIVATE_BODY",
        ))

    def snapshot(self):
        work = self.root / "work"
        work.mkdir(mode=0o700)
        test_backup.BackupManagerTest._write_workbook(work / "reminder_bot_current.xlsx")
        manager = BackupManager(
            "test", work, ZoneInfo("Europe/Moscow"), logging.getLogger("test.preflight"),
            backup_base=self.root / "rotation", require_mount=False, registry_path=self.db,
        )
        return asyncio.run(manager.create_snapshot("test"))

    def test_inventory_and_restore_preserve_queues_and_keys_without_exposing_rows(self):
        self.defer()
        with self.registry._connection() as db:
            db.execute("PRAGMA user_version=123")
            reminder_journal.enqueue(
                db, "sound", 12, "2030-01-06", "telegram", "auto", 24, key="PRIVATE_ACTIVE",
            )
            db.execute("UPDATE reminder_journal SET receipt_pending=1")
            db.execute("CREATE TABLE legacy (id INTEGER PRIMARY KEY, payload_json TEXT)")
            db.executemany("INSERT INTO legacy(payload_json) VALUES(?)",
                           [(value,) for value in ('["PRIVATE_NAME"]', '{}', '1', 'null', None, 'bad')])
            db.execute('CREATE UNIQUE INDEX "partial""idx" ON legacy(id DESC) WHERE id>1')
        before = self.seal()
        real_connect = sqlite3.connect

        def isolated(path, *args, **kwargs):
            self.assertNotIn(str(self.source), str(path))
            return real_connect(path, *args, **kwargs)

        with patch("sqlite3.connect", side_effect=isolated), \
                patch("socket.socket", side_effect=AssertionError("network")):
            report = self.create()
            self.assertEqual(check.verify(self.output, environment="test"), report)
        self.assertEqual(self.seal(), before)
        self.assertFalse(any(p.name.startswith(".") for p in self.root.iterdir()))
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for file in self.output.iterdir():
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("PRIVATE_", json.dumps(report))
        self.assertNotIn("55667788", json.dumps(report))
        inventory = report["databases"][check.DATABASE]["inventory"]
        self.assertEqual(inventory["user_version"], 123)
        self.assertEqual(inventory["journal"]["receipt_pending"], 1)
        self.assertEqual(inventory["journal"]["delivery_key"], 1)
        self.assertEqual(inventory["journal"]["active"], 1)
        tables = inventory["tables"]
        self.assertTrue(tables["service_members"]["foreign_keys"])
        self.assertEqual(tables["legacy"]["json_shapes"]["payload_json"],
                         dict(array=1, object=1, scalar=1, null=1, sql_null=1, invalid=1))
        index, = tables["legacy"]["indexes"]
        self.assertEqual((index["name"], index["unique"], index["partial"]), ('partial"idx', True, True))
        self.assertEqual(index["columns"][0][2], "id")
        receipts = report["databases"][check.RECEIPTS]["inventory"]
        self.assertEqual(receipts["tables"]["receipts"]["rows"], 1)
        with closing(sqlite3.connect(self.output / check.RECEIPTS)) as db:
            self.assertEqual(db.execute("SELECT key,body FROM receipts").fetchone(),
                             ("PRIVATE_KEY", "PRIVATE_BODY"))

    def test_inventory_distinguishes_legacy_plans_from_explicit_empty_snapshots(self):
        with self.registry._connection() as db:
            db.executemany("""INSERT INTO schedule_plans
                (service_id, month, dates_json, tasks_json, slots_json, approved_json,
                 approved_tasks_json, served_offsets_json, approved_slot_days_json,
                 message_id, message_ids_json, baseline_json, updated_at)
                VALUES ('sound', ?, '[]', '[]', '{}', '{}', ?, ?, ?, 55, ?, ?, 'now')""", [
                ('2026-11', None, None, None, None, '{"slots":{}}'),
                ('2026-12', '[]', '{}', '{}', '[55]', '{"slots":{}, "last_telegram":{}}'),
            ])
        inventory = self.create()["databases"][check.DATABASE]["inventory"]
        self.assertEqual(inventory["schedule_history"], {
            "approved": 2, "without_approved_tasks": 1, "without_approved_slot_days": 1,
            "without_served_offsets": 1, "only_first_message_id": 1, "baseline_without_last_telegram": 1,
        })

    def test_same_size_delivery_key_change_is_detected_even_if_file_digest_was_refreshed(self):
        self.defer()
        report = self.create()
        dest = self.output / check.RECEIPTS
        with closing(sqlite3.connect(dest)) as db, db:
            db.execute("UPDATE receipts SET key='PRIVATE_BAD'")
        report["databases"][check.RECEIPTS]["sha256"] = check._sha256(dest)
        manifest = self.output / check.MANIFEST
        manifest.write_text(json.dumps(report), encoding="utf-8")
        (self.output / check.CHECKSUM).write_text(check._sha256(manifest), encoding="ascii")
        with self.assertRaisesRegex(check.PreflightError, "Восстановленные данные"):
            check.verify(self.output, environment="test")

    def test_wal_replayed_for_both_databases_without_touching_source(self):
        self.defer()
        conns = [sqlite3.connect(path) for path in (self.db, self.spool)]
        for db in conns:
            self.addCleanup(db.close)
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO wal_test VALUES(42)")
            db.commit()
        before = self.seal()
        report = self.create()
        self.assertEqual(self.seal(), before)
        for name in (check.DATABASE, check.RECEIPTS):
            self.assertGreater(report["source_bytes"][name + "-wal"], 0)
            self.assertEqual(report["databases"][name]["inventory"]["tables"]["wal_test"]["rows"], 1)
        check.verify(self.output, environment="test")

    def reused_wal(self):
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
        page = db.execute("PRAGMA page_size").fetchone()[0]
        for count in (6, 4, 2):
            self.assertEqual(db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0], 0)
            for _ in range(count):
                db.execute("INSERT INTO wal_test DEFAULT VALUES")
                db.commit()
        wal = self.db.with_name(self.db.name + "-wal")
        self.assertGreaterEqual(wal.stat().st_size, 32 + 6 * (page + 24))
        return wal, page + 24

    def test_wal_restart_keeps_stale_allocated_frames_beyond_current_generation(self):
        self.reused_wal()
        before = self.seal()
        report = self.create()
        self.assertEqual(self.seal(), before)
        self.assertEqual(report["databases"][check.DATABASE]["inventory"]["tables"]["wal_test"]["rows"], 12)
        with closing(sqlite3.connect(self.output / check.DATABASE)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wal_test").fetchone()[0], 12)

    def test_single_checkpointed_tail_frame_matches_database_page(self):
        db = sqlite3.connect(self.db)
        self.addCleanup(db.close)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for _ in range(2):
            db.execute("INSERT INTO wal_test DEFAULT VALUES")
            db.commit()
        db.execute("PRAGMA wal_checkpoint(RESTART)")
        db.execute("INSERT INTO wal_test DEFAULT VALUES")
        db.commit()
        stride = db.execute("PRAGMA page_size").fetchone()[0] + 24
        self.assertEqual(self.db.with_name(self.db.name + "-wal").stat().st_size, 32 + 2 * stride)
        report = self.create()
        self.assertEqual(report["databases"][check.DATABASE]["inventory"]["tables"]["wal_test"]["rows"], 3)

    def test_superseded_singleton_requires_evidence_of_a_later_checkpoint(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("CREATE TABLE wal_test (id INTEGER PRIMARY KEY)")
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for count in (3, 2, 1):
                for _ in range(count):
                    db.execute("INSERT INTO wal_test DEFAULT VALUES")
                    db.commit()
                if count > 1:
                    self.assertEqual(db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0], 0)
            wal = self.db.with_name(self.db.name + "-wal")
            stride = db.execute("PRAGMA page_size").fetchone()[0] + 24
            original = wal.read_bytes()
            self.assertEqual(len(original), 32 + 3 * stride)
            frozen = self.source / "three.sqlite3"
            shutil.copyfile(self.db, frozen)
            frozen.chmod(0o600)
            sidecar = frozen.with_name(frozen.name + "-wal")
            for offset in (32 + stride + 24, 32 + 2 * stride, None):
                with self.subTest(offset=offset):
                    data = bytearray(original)
                    if offset is not None:
                        data[offset] ^= 1
                    sidecar.write_bytes(data)
                    sidecar.chmod(0o600)
                    if offset is not None:
                        with self.assertRaises(check.PreflightError):
                            check.create(frozen, self.output, environment="test", revision="1234567", writers_stopped=True)
                        self.assertFalse(self.output.exists())
                    else:
                        report = check.create(frozen, self.output, environment="test", revision="1234567", writers_stopped=True)
                        self.assertEqual(report["databases"][check.DATABASE]["inventory"]["tables"]["wal_test"]["rows"], 6)

    def test_header_only_wal_requires_valid_header(self):
        wal, _ = self.reused_wal()
        frozen = self.source / "header.sqlite3"
        shutil.copyfile(self.db, frozen)
        frozen.chmod(0o600)
        sidecar = frozen.with_name(frozen.name + "-wal")
        header = wal.read_bytes()[:32]
        for offset in (0, 8, 24, None):
            with self.subTest(offset=offset):
                data = bytearray(header)
                if offset is not None:
                    data[offset] ^= 1
                sidecar.write_bytes(data)
                sidecar.chmod(0o600)
                if offset is not None:
                    with self.assertRaises(check.PreflightError):
                        check.create(frozen, self.output, environment="test", revision="1234567", writers_stopped=True)
                else:
                    check.create(frozen, self.output, environment="test", revision="1234567", writers_stopped=True)
                    check.verify(self.output, environment="test")

    def test_reused_wal_rejects_truncation_and_damage_after_a_valid_commit(self):
        wal, stride = self.reused_wal()
        original = wal.read_bytes()
        second = 32 + stride
        frozen = self.source / "frozen.sqlite3"
        shutil.copyfile(self.db, frozen)
        frozen.chmod(0o600)
        copy = frozen.with_name(frozen.name + "-wal")
        for damage in ("truncated", "page", "salt1", "salt2", "both_salts", "old_page", "first_frame"):
            with self.subTest(damage=damage):
                data = bytearray(original)
                if damage == "truncated":
                    del data[second + stride - 1:]
                elif damage == "both_salts":
                    data[second + 8:second + 16] = original[second + stride + 8:second + stride + 16]
                elif damage == "old_page":
                    data[second + 2 * stride + 24] ^= 1
                elif damage == "salt1":
                    data[second + 8:second + 12] = original[second + stride + 8:second + stride + 12]
                else:
                    offset = {"page": second + 24, "salt2": second + 12, "first_frame": 32 + 24}[damage]
                    data[offset] ^= 1
                copy.write_bytes(data)
                copy.chmod(0o600)
                before = self.seal()
                with self.assertRaises(check.PreflightError):
                    check.create(frozen, self.output, environment="test", revision="1234567", writers_stopped=True)
                self.assertEqual(before, self.seal())
                self.assertFalse(self.output.exists())

    def test_archive_survives_rotation_and_snapshot_must_match_source(self):
        snapshot = self.snapshot()
        before = {p.name: check._sha256(p) for p in snapshot.iterdir()}
        report = self.create(snapshot=snapshot)
        self.assertEqual(before, {p.name: check._sha256(p) for p in snapshot.iterdir()})
        with self.registry._connection() as db:
            db.execute("UPDATE services SET name='changed' WHERE id='sound'")
        previous = self.output
        self.output = self.root / "second"
        with self.assertRaisesRegex(check.PreflightError, "разным состояниям"):
            self.create(snapshot=snapshot)
        self.assertFalse(self.output.exists())
        shutil.rmtree(snapshot)
        self.assertEqual(check.verify(previous, environment="test"), report)
        (previous / "snapshot" / "schedule.xlsx").write_bytes(b"damaged")
        with self.assertRaises((RuntimeError, ValueError)):
            check.verify(previous, environment="test")

    def test_rejects_bad_digests_environment_and_incomplete_bundle(self):
        self.defer()
        self.create()
        with self.assertRaises(check.PreflightError):
            check.verify(self.output, environment="prod")
        with self.assertRaises(check.PreflightError):
            check.verify(self.output, environment="test", expected_sha256="0" * 64)
        spool = self.output / check.RECEIPTS
        spool.write_bytes(b"tampered")
        with self.assertRaises(check.PreflightError):
            check.verify(self.output, environment="test")
        spool.unlink()
        with self.assertRaises(check.PreflightError):
            check.verify(self.output, environment="test")

    def test_rehearsal_requires_an_external_digest_before_yielding_any_files(self):
        self.create()
        for expected in (None, "", " ", "0" * 64, "z" * 64, 42):
            with self.subTest(expected=expected), self.assertRaises(check.PreflightError):
                with check.restored_copy(self.output, environment="test", expected_sha256=expected):
                    self.fail("An unauthenticated package was exposed to the migration")
        self.assertFalse(any(path.name.startswith(".restore-") for path in self.root.iterdir()))

    def test_rehearsal_is_disposable_even_after_commits_and_interruption(self):
        self.defer()
        report = self.create(snapshot=self.snapshot())
        before = self.seal()
        files = {path: check._sha256(path) for path in self.output.rglob("*") if path.is_file()}
        digest = files[self.output / check.MANIFEST]
        for interrupted in (True, False):
            with self.assertRaises(KeyboardInterrupt) if interrupted else nullcontext():
                with check.restored_copy(
                    self.output, environment="test", expected_sha256=digest,
                ) as (restored, inventory):
                    self.assertEqual(inventory, report)
                    self.assertEqual(restored.stat().st_mode & 0o777, 0o700)
                    for name in (check.DATABASE, check.RECEIPTS):
                        path = restored / name
                        self.assertFalse(path.samefile(self.output / name))
                        with closing(sqlite3.connect(path)) as db, db:
                            db.execute("PRAGMA journal_mode=WAL")
                            db.execute("CREATE TABLE rehearsal_only(id INTEGER PRIMARY KEY)")
                            if name == check.RECEIPTS:
                                self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
                                db.execute("DELETE FROM receipts")
                    (restored / "snapshot" / "schedule.xlsx").write_bytes(b"modified")
                    if interrupted:
                        raise KeyboardInterrupt

            self.assertFalse(any(path.name.startswith(".restore-") for path in self.root.iterdir()))
            self.assertEqual(self.seal(), before)
            self.assertEqual({path: check._sha256(path) for path in files}, files)
            self.assertEqual(check.verify(self.output, environment="test", expected_sha256=digest), report)

    def test_rejects_spool_that_cannot_replay_telegram_receipts(self):
        self.spool.touch(mode=0o600)
        with closing(sqlite3.connect(self.spool)) as db, db:
            db.execute("CREATE TABLE receipts(key TEXT PRIMARY KEY,chat INTEGER,mid INTEGER,sent TEXT)")
        with self.assertRaisesRegex(check.PreflightError, "квитанций"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_receipt_spool_requires_replay_order(self):
        self.defer()
        with closing(sqlite3.connect(self.spool)) as db, db:
            ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name='receipts'").fetchone()[0]
            db.execute("ALTER TABLE receipts RENAME TO old_receipts")
            db.execute(ddl + " WITHOUT ROWID")
            db.execute("INSERT INTO receipts SELECT * FROM old_receipts")
            db.execute("DROP TABLE old_receipts")
        with self.assertRaisesRegex(check.PreflightError, "квитанций"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_verification_rejects_receipts_missing_from_database_list_but_present_in_source_inventory(self):
        self.defer()
        report = self.create()
        report["databases"].pop(check.RECEIPTS)
        (self.output / check.RECEIPTS).unlink()
        manifest = self.output / check.MANIFEST
        manifest.write_text(json.dumps(report), encoding="utf-8")
        (self.output / check.CHECKSUM).write_text(check._sha256(manifest), encoding="ascii")
        with self.assertRaises(check.PreflightError):
            check.verify(self.output, environment="test")

    def test_aborts_if_receipt_arrives_during_backup(self):
        original = check._backup

        def racing(raw, dest):
            result = original(raw, dest)
            self.defer()
            return result

        with patch.object(check, "_backup", racing):
            with self.assertRaisesRegex(check.PreflightError, "Источник изменился"):
                self.create()
        self.assertTrue(self.spool.exists())
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_rejects_even_one_foreign_key_violation(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("CREATE TABLE bad_fk (service TEXT REFERENCES services(id))")
            db.execute("INSERT INTO bad_fk VALUES('missing')")
        with self.assertRaisesRegex(check.PreflightError, "внешних ключей"):
            self.create()
        self.assertFalse(self.output.exists())

    def test_insecure_inputs_and_existing_destinations_are_never_repaired(self):
        for value in (False, "false", 1):
            with self.assertRaises(check.PreflightError):
                self.create(writers_stopped=value)
        self.spool.symlink_to(self.db)
        with self.assertRaises(check.PreflightError):
            self.create()
        self.spool.unlink()
        os.link(self.db, self.spool)
        with self.assertRaises(check.PreflightError):
            self.create()
        self.spool.unlink()
        self.db.chmod(0o644)
        with self.assertRaises(check.PreflightError):
            self.create()
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o644)
        self.db.chmod(0o600)
        self.output.mkdir(mode=0o700)
        with self.assertRaises(check.PreflightError):
            self.create()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_orphaned_or_unrecoverable_sidecars_block_publication(self):
        for name in (self.spool.name + "-wal", self.db.name + "-journal", self.db.name + "-wal"):
            with self.subTest(name=name):
                path = self.source / name
                path.write_bytes(b"invalid")
                path.chmod(0o600)
                before = self.seal()
                with self.assertRaises(check.PreflightError):
                    self.create()
                self.assertEqual(before, self.seal())
                self.assertFalse(self.output.exists())
                path.unlink()

    def test_insufficient_space_and_interruption_leave_no_partial_package(self):
        before = self.seal()
        with patch.object(shutil, "disk_usage", return_value=shutil.disk_usage(self.root)._replace(free=0)):
            with self.assertRaisesRegex(check.PreflightError, "места"):
                self.create()
        with patch.object(check, "verify", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.create()
        self.assertEqual(self.seal(), before)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_cli_round_trip_and_redacted_failure(self):
        args = ["--database", str(self.db), "--output", str(self.output), "--environment", "test",
                "--revision", "abcdef0", "--writers-stopped"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check.main(args), 0)
        result = json.loads(out.getvalue())
        self.assertTrue(result["verified"])
        self.assertFalse(result["snapshot"])
        self.assertFalse(result["receipts"])
        verify = ["--verify", str(self.output), "--environment", "test"]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(check.main(verify + ["--expected-sha256", result["sha256"]]), 0)
        with patch.object(check, "_inspect_copy", side_effect=sqlite3.DatabaseError("PRIVATE_NAME")):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(check.main(verify), 1)
        self.assertNotIn("PRIVATE_NAME", err.getvalue())
        self.assertNotIn(str(self.root), err.getvalue())

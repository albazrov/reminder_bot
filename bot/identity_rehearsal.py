"""Rehearse #198 on a restore or prepare the additive catalog for a deployed bot."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path

from . import db_preflight as preflight, identity_catalog
from .service_registry import ServiceRegistry
from .team_directory import compare_rosters


VERSION = 2
# Last released identity_catalog.py, with the same DDL and label-based contact lookup.
_PREVIOUS_CATALOG = (1, "b8f0cae538575eda72d6e2ade110cbe3d7702bf27c1634d82f76c886081c9dbb")
JOURNAL = "identity_migrations"
CATALOG = {"users", "user_accounts", "memberships", "membership_issues", "issues", "identity_sources", "identity_review"}


class MigrationError(Exception):
    """Inconsistent migration state. Do not expose row values to the console."""


def _checksum():
    return hashlib.sha256(Path(identity_catalog.__file__).read_bytes()).hexdigest()


def _catalog_schema(db):
    return {
        name: (kind, table, sql) for name, kind, table, sql in db.execute(
            "SELECT name, type, tbl_name, sql FROM sqlite_schema"
        ) if table.lower() in CATALOG
    }


def _expected_schema():
    # SQLite ignores CREATE INDEX IF NOT EXISTS even for a namesake on another table.
    with closing(sqlite3.connect(":memory:")) as clean:
        clean.execute("PRAGMA foreign_keys=ON")
        clean.execute("BEGIN")
        identity_catalog.create_catalog(clean)
        return _catalog_schema(clean)


def _legacy_sequences(db):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        return []
    return [(name, seq) for name, seq in db.execute("SELECT name, seq FROM sqlite_sequence ORDER BY rowid")
            if name not in CATALOG]


def _migrate_copy(registry: ServiceRegistry):
    """Run one atomic phase. An interrupted attempt leaves no new objects."""
    with closing(registry._connect()) as db, db:
        return _migrate_connection(db)


def _migrate_connection(db):
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("BEGIN IMMEDIATE")
    objects = {row[0].lower() for row in db.execute("SELECT name FROM sqlite_schema")}
    counters = _legacy_sequences(db)
    digest = _checksum()
    history = []
    if JOURNAL in objects:
        history = [tuple(row) for row in db.execute(
            "SELECT version, checksum FROM identity_migrations ORDER BY version"
        )]
        known = ([_PREVIOUS_CATALOG], [(VERSION, digest)], [_PREVIOUS_CATALOG, (VERSION, digest)])
        if history not in known or not CATALOG <= objects:
            raise MigrationError("Несовместимая версия справочников.")
    else:
        if objects & CATALOG:
            raise MigrationError("Обнаружены справочники без журнала миграции.")
        db.execute("""
            CREATE TABLE identity_migrations (
                version INTEGER PRIMARY KEY,
                checksum TEXT NOT NULL,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        identity_catalog.create_catalog(db)

    if _catalog_schema(db) != _expected_schema():
        raise MigrationError("Схема или индексы справочников не соответствуют версии.")
    if history == [_PREVIOUS_CATALOG]:
        identity_catalog.split_task_sources(db)
    if not history or history == [_PREVIOUS_CATALOG]:
        db.execute("INSERT INTO identity_migrations(version, checksum) VALUES (?,?)", (VERSION, digest))
    counts = identity_catalog.backfill_catalog(db)
    if _legacy_sequences(db) != counters:
        raise MigrationError("Изменились счётчики исходных таблиц.")
    for table, columns in (
        ("service_tasks", "name"), ("service_members", "name"), ("responsible_contacts", "task, telegram_id"),
    ):
        expected = {tuple(row) for row in db.execute(f"SELECT service_id, {columns} FROM {table}")}
        # service_members also supplies separate task references from its JSON fields.
        mapped = {
            (service, *json.loads(key)) for service, key in db.execute(
                "SELECT service_id, source_key FROM identity_sources "
                "WHERE source_table=? AND retired_at IS NULL AND "
                "((?='service_tasks' AND issue_id IS NOT NULL) OR membership_id IS NOT NULL)",
                (table, table),
            )
        }
        if expected != mapped:
            raise MigrationError("Утеряна связь с исходной записью.")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise MigrationError("Нарушена целостность связей.")
    from . import identity_sync
    differences = identity_sync.prepare(db)
    if any(differences.values()):
        raise MigrationError(f"Расхождения в истории: {differences}")
    # Rebuilding reminder texts also rebuilds their schedules and delivery children.
    # Keep counters even when the most recently issued ID has since been deleted.
    current = dict(_legacy_sequences(db))
    if any(current.get(name) != seq for name, seq in counters if name not in identity_sync.TABLES):
        raise MigrationError("Изменились счётчики исходных таблиц.")
    # Historical assignments with no proven owner add distinct review users.
    return {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in counts}


def _source_digest(path):
    # Include the receipt spool and committed WAL frames. Shared-memory lock
    # state is transient and has no place in a recovery point.
    files = preflight._sources(path)
    hashes = {name: preflight._sha256(info[0]) for name, info in files.items()
              if not name.endswith(("-shm", "-journal"))}
    if files != preflight._sources(path):
        raise MigrationError("База изменилась во время сверки контрольной копии.")
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def _projection_checksum(db):
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='identity_projection'").fetchone():
        return db.execute("SELECT checksum FROM identity_projection WHERE version=1").fetchone()[0]
    return None


def _migration_state(db):
    history = ()
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='identity_migrations'").fetchone():
        history = tuple(tuple(row) for row in db.execute(
            "SELECT version,checksum FROM identity_migrations ORDER BY version"
        ))
    calendar = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='task_calendar_revisions' AND type='table'"
    ).fetchone()
    return _projection_checksum(db), history, bool(calendar)


@contextmanager
def _control_copy(registry, db, revision, *, environment="test"):
    """Retain a verified backup on success or ambiguous commit, not on clean rollback."""
    from .identity_sync import LABEL_KEY_CHECKSUM, PRE_REMINDER_CHECKSUM

    previous = _migration_state(db)
    projection, history, calendar = previous
    calendar_upgrade = projection is not None and not calendar
    if revision is None or (not calendar_upgrade and projection not in (None, LABEL_KEY_CHECKSUM, PRE_REMINDER_CHECKSUM)
                            and history != (_PREVIOUS_CATALOG,)):
        yield
        return
    # Keep a separate recovery point for each upgrade, preserving the first install.
    source = registry.path.name + (repr((projection, history)) if projection or history else "")
    if calendar_upgrade:
        source += ":task_calendar_revisions"
    key = hashlib.sha256(source.encode()).hexdigest()[:16]
    root = registry.path.parent / f"before-identity-{key}"
    created = False
    try:
        with closing(registry._connect()) as lock:
            lock.execute("BEGIN IMMEDIATE")
            try:
                root.mkdir(mode=0o700)
                created = True
            except FileExistsError:
                preflight._directory(root)
            fingerprint = _source_digest(registry.path)
            bundle = root / "restore"
            seal = root / "source.sha256"
            if created:
                preflight.create(registry.path, bundle, environment=environment,
                                 revision=revision, writers_stopped=True)
            elif set(root.iterdir()) != {bundle, seal}:
                raise MigrationError("Незавершённая контрольная копия. Сохраните её отдельно перед повтором.")
            preflight._directory(bundle)
            with preflight._read_private(bundle / preflight.CHECKSUM) as stream:
                digest = stream.read(128).decode("ascii").strip()
            report = preflight.verify(bundle, environment=environment, expected_sha256=digest)
            evidence = f"{fingerprint} {digest}\n".encode()
            if created:
                preflight._write_private(seal, evidence)
                preflight._fsync_directory(root)
                preflight._fsync_directory(root.parent)
            with preflight._read_private(seal) as stream:
                if (stream.read(len(evidence) + 1) != evidence or report["revision"] != revision
                        or _source_digest(registry.path) != fingerprint):
                    raise MigrationError("Контрольная копия не соответствует источнику или сборке.")
        yield
    except BaseException:
        # Only this attempt's new private directory can be removed. Never
        # prune prior recovery points. Leave it intact on uncertain DB state.
        if created and not db.in_transaction and _migration_state(db) == previous:
            shutil.rmtree(root)
        raise


def prepare_test_catalog(registry: ServiceRegistry, *, revision=None) -> dict:
    """Compatibility entry point for isolated test fixtures and rehearsal scripts."""
    return prepare_catalog(registry, environment="test", revision=revision)


def prepare_catalog(registry: ServiceRegistry, *, environment: str, revision: str | None) -> dict:
    """Check a snapshot before changing a deployed registry. Legacy tables stay authoritative."""
    if environment not in {"test", "prod"} or (environment == "prod" and not re.fullmatch(r"[a-f0-9]{40}", revision or "")):
        raise MigrationError("Для переноса требуется известное окружение и версия PROD.")
    with closing(registry._connect()) as db, closing(sqlite3.connect(":memory:")) as copy:
        before_version = db.execute("PRAGMA data_version").fetchone()[0]
        copy.row_factory = sqlite3.Row
        copy.execute("PRAGMA foreign_keys=ON")
        db.backup(copy)
        with copy:
            first = _migrate_connection(copy)
        before = copy.total_changes
        with copy:
            if _migrate_connection(copy) != first or copy.total_changes != before:
                raise MigrationError("Повторная миграция изменила данные.")
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise MigrationError("Не пройдена проверка SQLite.")
            comparison = compare_rosters(registry, copy)
        with _control_copy(registry, db, revision, environment=environment), db:
            _migrate_connection(db)
            if db.execute("PRAGMA data_version").fetchone()[0] != before_version:
                raise MigrationError("База изменилась во время проверки.")
            if compare_rosters(registry, db) != comparison:
                raise MigrationError("Состав изменился после проверки.")
        return comparison


def _legacy_values(db, original):
    """Compare every old field independently of the new keys and physical row order."""
    result = {}
    for table in ("service_members", "member_together", "service_tasks", "service_task_dependencies",
                  "service_display_names", "service_member_exclusions", "identity_exclusions",
                  "responsible_contacts", "service_confirmations", "service_replacements",
                  "username_bindings", "user_reminder_texts", "user_reminder_schedules",
                  "user_reminder_deliveries", "identity_projection"):
        if table not in original["tables"]:
            continue
        columns = [preflight._quote(c["name"]) for c in original["tables"][table]["columns"]
                   if not c["hidden"] and (table, c["name"]) != ("identity_projection", "checksum")]
        # Roster and task editors use source rowids to preserve the original order.
        projection = table == "identity_exclusions"
        fields = ",".join(columns if projection else ["rowid", *columns])
        digest = hashlib.sha256()
        order = fields if projection else "rowid"
        for row in db.execute(f"SELECT {fields} FROM {table} ORDER BY {order}"):
            digest.update(repr(tuple(row)).encode() + b"\n")
        result[table] = digest.digest()
    return result


def rehearse(bundle: Path, *, environment: str, expected_sha256: str) -> dict:
    """Compare every legacy table and repeat the migration on the same restore."""
    with preflight.restored_copy(
        bundle, environment=environment, expected_sha256=expected_sha256,
    ) as (directory, report):
        path = directory / preflight.DATABASE
        registry = ServiceRegistry(path)
        original = report["databases"][preflight.DATABASE]["inventory"]
        # A restore from the catalog-only release already contains live identifiers.
        # Backfill may add review users or retire stale sources, never recycle IDs.
        keys = {"users": "user_id", "memberships": "membership_id,service_id,user_id",
                "issues": "issue_id,service_id", "user_accounts": "account_id,user_id",
                "identity_sources": "source_id", "identity_review": "review_id",
                JOURNAL: "version,checksum,applied_at"}

        def identifiers(db):
            return {name: {tuple(r) for r in db.execute(f"SELECT {fields} FROM {name}")}
                    for name, fields in keys.items() if name in original["tables"]}

        with closing(registry._connect()) as db:
            prior_ids = identifiers(db)
            prior_values = _legacy_values(db, original)
        counts = _migrate_copy(registry)
        with closing(registry._connect()) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            comparison = compare_rosters(registry, db)
            if any(not prior_ids[name] <= current for name, current in identifiers(db).items()):
                raise MigrationError("Изменились идентификаторы справочников.")
            if prior_values != _legacy_values(db, original):
                raise MigrationError("Изменилась исходная таблица.")
        first = preflight._inspect_copy(path)
        # New AUTOINCREMENT tables add rows to SQLite's internal counters.
        for table, metadata in original["tables"].items():
            if table in CATALOG or table in prior_values or table in (JOURNAL, "sqlite_sequence"):
                continue
            current = first["tables"].get(table)
            if table == "assignments" and current:
                # The authenticated schema upgrade replaces only its unique index.
                current = {**current, "indexes": metadata["indexes"]}
            if current != metadata:
                raise MigrationError("Изменилась исходная таблица.")
        if _migrate_copy(registry) != counts or preflight._inspect_copy(path) != first:
            raise MigrationError("Повторная миграция изменила данные.")
        return {
            "environment": environment, "revision": report["revision"], "sqlite": sqlite3.sqlite_version,
            "roster_comparison": comparison,
            "migration": VERSION, "checksum": _checksum(), "catalog": counts,
            "verified_snapshot": report["snapshot_sha256"] is not None,
            "verified_receipts": preflight.RECEIPTS in report["databases"],
            "legacy_unchanged": True, "repeat_unchanged": True,
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--environment", choices=("test", "prod"), required=True)
    parser.add_argument("--expected-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = rehearse(**vars(args))
    except (MigrationError, preflight.PreflightError, sqlite3.Error, OSError, ValueError,
            TypeError, KeyError, IndexError, AttributeError, RuntimeError, OverflowError):
        print("Репетиция не пройдена. Проверьте копию, версию схемы и контрольную сумму.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

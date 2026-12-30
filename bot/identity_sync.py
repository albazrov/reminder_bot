"""Transactional identity projection. The legacy sender remains the sole owner of receipts."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import uuid

from . import identity_catalog, identity_delivery, identity_plans, identity_relations
from . import reminder_issues, delivery_key_migration, member_key_migration, task_key_migration


STAGES = (identity_relations, identity_plans, identity_delivery)
CORE = {"group_reminder_issues", "identity_write_guard", "identity_operations", "identity_pending", "identity_projection"}
CATALOG_INPUTS = {
    "services", "readiness_settings", "service_tasks", "service_members", "responsible_contacts",
    *identity_catalog._DIRECT_TASK_SOURCES, *(table for table, _, _ in identity_catalog._TASK_SNAPSHOTS),
}
INPUTS = CATALOG_INPUTS.union(*(m.SOURCE_TABLES for m in STAGES))
TABLES = CORE.union(*(m.TABLES for m in STAGES))
# Accepted exact schemas before group reminder links and before assignment IDs, respectively.
PRE_REMINDER_CHECKSUM = "8df6366fc29a59ab5e043472d300a9e4e2ccff8487c21746cdb9b1b202a336fc"
LABEL_KEY_CHECKSUM = "046f9a260f8e69b109248410ec33c57c1928b1298c2fa9d6c94276866d267472"


class ProjectionError(RuntimeError):
    """Stop a write rather than commit an inconsistent projection."""


def _create(db):
    db.execute("""CREATE TABLE identity_operations (
        operation_id TEXT PRIMARY KEY NOT NULL, actor_telegram_id INTEGER,
        actor_user_id INTEGER REFERENCES users(user_id), origin TEXT NOT NULL,
        created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX identity_operation_actor ON identity_operations(actor_user_id, created_at)")
    # A legacy registry enables foreign keys but cannot clear these markers.
    # COMMIT must fail until the paired write has completed.
    db.execute("CREATE TABLE identity_write_guard (id INTEGER PRIMARY KEY CHECK(id<0))")
    db.execute("""CREATE TABLE identity_pending (
        source TEXT NOT NULL PRIMARY KEY,
        guard INTEGER REFERENCES identity_write_guard(id) DEFERRABLE INITIALLY DEFERRED
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE identity_projection (
        version INTEGER PRIMARY KEY CHECK(version=1), checksum TEXT NOT NULL, installed_at TEXT NOT NULL)""")
    for verb in ("UPDATE", "DELETE"):
        db.execute(f"CREATE TRIGGER identity_operations_no_{verb.lower()} BEFORE {verb} ON identity_operations "
                   "BEGIN SELECT RAISE(ABORT, 'Immutable identity operation'); END")
    for module in STAGES:
        module.create_schema(db)
    reminder_issues.create(db)


def _schema(db):
    return sorted((kind, name, table, sql) for kind, name, table, sql in db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema"
    ) if table in TABLES)


def _triggers():
    for table in sorted(INPUTS):
        for verb in ("INSERT", "UPDATE", "DELETE"):
            name = f"identity_track_{table}_{verb.lower()}"
            # The durable MAX acknowledgement commits before the cursor update.
            # Preserve it even if the second transaction fails, then reconcile on restart.
            guard = "NULL" if table == "max_pending_receipts" else "1"
            yield name, (f"CREATE TRIGGER {name} AFTER {verb} ON {table} BEGIN "
                         f"INSERT INTO identity_pending(source,guard) SELECT '{table}',{guard} WHERE NOT EXISTS "
                         f"(SELECT 1 FROM identity_pending WHERE source='{table}'); END")


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _checksum(schema, triggers):
    return hashlib.sha256(json.dumps([schema, triggers], sort_keys=True).encode()).hexdigest()


def _installed_triggers(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' "
                           "AND name GLOB 'identity_track_*'"))


def _install(db):
    with closing(sqlite3.connect(":memory:")) as clean:
        clean.execute("PRAGMA foreign_keys=ON")
        clean.execute("BEGIN")
        _create(clean)
        expected = _schema(clean)
    triggers = dict(_triggers())
    checksum = _checksum(expected, triggers)
    objects = {row[0].lower() for row in db.execute("SELECT name FROM sqlite_schema")}
    first = "identity_projection" not in objects
    if first:
        if objects.intersection(TABLES):
            raise ProjectionError("Обнаружена неполная схема истории.")
        _create(db)
        for sql in triggers.values():
            db.execute(sql)
        db.execute("INSERT INTO identity_projection VALUES (1,?,?)", (checksum, _stamp()))
    actual = _installed_triggers(db)
    installed = [tuple(r) for r in db.execute("SELECT version,checksum FROM identity_projection")]
    if not first and installed in ([(1, LABEL_KEY_CHECKSUM)], [(1, PRE_REMINDER_CHECKSUM)]):
        previous = installed[0][1]
        if _checksum(_schema(db), actual) != previous:
            raise ProjectionError("Повреждена прежняя схема истории.")
        if previous == LABEL_KEY_CHECKSUM:
            identity_plans.migrate_assignment_key(db)
            identity_relations.migrate_exclusion_key(db)
        reminder_issues.create(db)
        reminder_issues.reconcile(db, writing=True)
        db.execute("UPDATE identity_projection SET checksum=? WHERE version=1", (checksum,))
        installed = [tuple(r) for r in db.execute("SELECT version,checksum FROM identity_projection")]
    if _schema(db) != expected or actual != triggers or installed != [(1, checksum)]:
        raise ProjectionError("Схема или версия истории не совпадает.")
    return first


def _operation(db, actor, origin):
    user = None
    if actor is not None:
        row = db.execute("SELECT user_id FROM user_accounts WHERE provider='telegram' "
                         "AND external_id=? AND valid_to IS NULL", (str(actor),)).fetchone()
        user = row[0] if row else None
    key = uuid.uuid4().hex
    db.execute("INSERT INTO identity_operations VALUES (?,?,?,?,?)", (key, actor, user, origin, _stamp()))
    return key


def sync(db, *, actor=None, origin=None, baseline=False):
    """Run before COMMIT, including writes from the web worker and Telegram callbacks."""
    identity_catalog._check_transaction(db)
    dirty = {r[0] for r in db.execute("SELECT source FROM identity_pending")}
    if not baseline and not dirty:
        return
    if dirty & CATALOG_INPUTS and not baseline:
        identity_catalog.backfill_catalog(db)
        if "service_tasks" in dirty:
            task_key_migration.refresh(db)
        if "service_members" in dirty:
            member_key_migration.refresh(db)
    operation = _operation(db, actor, origin or "registry")
    for module in STAGES:
        if baseline or dirty.intersection(module.SOURCE_TABLES) or (
            module is identity_relations and dirty.intersection(CATALOG_INPUTS)
        ):
            module.sync(db, operation, baseline=baseline)
    if (baseline or "group_reminders" in dirty) and reminder_issues.installed(db):
        reminder_issues.reconcile(db, writing=True)
    if dirty & delivery_key_migration.TABLES:
        delivery_key_migration.refresh(db, dirty)
    db.execute("DELETE FROM identity_pending")


def prepare(db):
    first = _install(db)
    sync(db, baseline=first, origin="baseline" if first else "reconciliation")
    reminder_issues.reconcile(db, writing=False)
    task_key_migration.prepare(db)
    delivery_key_migration.prepare(db)
    delivery_key_migration.index_service_lookups(db)
    task_key_migration.reject_active_reuse(db)
    member_key_migration.prepare(db)
    from . import task_calendar
    task_calendar.install(db)
    if _installed_triggers(db) != dict(_triggers()):
        raise ProjectionError("Нарушена регистрация изменений после переноса ключей.")
    result = {module.__name__.split(".")[-1]: len(module.discrepancies(db)) for module in STAGES}
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ProjectionError("Нарушена целостность истории.")
    return result


def read_plan(db, plan):
    """Use ordered ID-backed assignments only if the legacy snapshot is identical."""
    if not plan or db.execute("SELECT 1 FROM identity_pending LIMIT 1").fetchone():
        return plan
    for kind, key in (("draft", "slots"), ("approved", "approved")):
        if plan[key] is None:
            continue
        slots = identity_plans.read_slots(db, plan["service_id"], plan["month"], kind)
        if slots == plan[key]:
            # Preserve the original ordering of dates and task keys, including empty cells.
            plan[key] = {day: {task: slots[day][task] for task in tasks}
                         for day, tasks in plan[key].items()}
    return plan

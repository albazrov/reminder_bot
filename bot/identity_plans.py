"""Immutable schedule snapshots and their projection into service-scoped assignments.

The registry owns the transaction. Only the head of each stream is mutable.
A historical label is evidence for display, never evidence of account ownership.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict, deque
from datetime import date, timedelta

from .identity_catalog import _check_transaction, _json
from .services import task_day_key

TABLES = {"plans", "plan_versions", "plan_heads", "plan_days", "assignments", "assignment_changes",
          "identity_plan_review"}
SOURCE_TABLES = {"service_members", "responsible_contacts", "schedule_plans", "max_schedule_publications"}

_DDL = (
    """CREATE TABLE IF NOT EXISTS plans (
        plan_id INTEGER PRIMARY KEY AUTOINCREMENT,
        service_id TEXT NOT NULL REFERENCES services(id),
        month TEXT NOT NULL,
        UNIQUE (service_id, month),
        UNIQUE (service_id, plan_id)
    )""",
    """CREATE TABLE IF NOT EXISTS plan_versions (
        version_id INTEGER PRIMARY KEY AUTOINCREMENT,
        plan_id INTEGER NOT NULL,
        service_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('draft','approved','telegram','max')),
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        previous_version_id INTEGER,
        source_json TEXT,
        baseline INTEGER NOT NULL CHECK (baseline IN (0,1)),
        FOREIGN KEY (service_id, plan_id) REFERENCES plans(service_id, plan_id),
        FOREIGN KEY (plan_id, kind, previous_version_id) REFERENCES plan_versions(plan_id, kind, version_id),
        UNIQUE (plan_id, kind, version_id),
        UNIQUE (service_id, version_id),
        UNIQUE (operation_id, plan_id, kind)
    )""",
    """CREATE TABLE IF NOT EXISTS plan_heads (
        plan_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        version_id INTEGER NOT NULL UNIQUE,
        PRIMARY KEY (plan_id, kind),
        FOREIGN KEY (plan_id, kind, version_id) REFERENCES plan_versions(plan_id, kind, version_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS plan_days (
        version_id INTEGER NOT NULL REFERENCES plan_versions(version_id),
        source_day TEXT NOT NULL,
        position INTEGER NOT NULL CHECK (position >= 0),
        PRIMARY KEY (version_id, source_day),
        UNIQUE (version_id, position)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS assignments (
        assignment_id INTEGER PRIMARY KEY AUTOINCREMENT,
        version_id INTEGER NOT NULL,
        service_id TEXT NOT NULL,
        issue_id INTEGER NOT NULL,
        user_id INTEGER REFERENCES users(user_id),
        membership_id INTEGER,
        source_day TEXT NOT NULL,
        sunday TEXT,
        starts_on TEXT NOT NULL,
        ends_on TEXT NOT NULL CHECK (ends_on >= starts_on),
        task_name TEXT NOT NULL,
        task_position INTEGER NOT NULL CHECK (task_position >= 0),
        position INTEGER NOT NULL CHECK (position >= 0),
        person_key TEXT,
        label TEXT,
        telegram_id INTEGER,
        resolution TEXT NOT NULL CHECK (resolution IN ('empty','review','verified')),
        exceptions_json TEXT,
        personal_day INTEGER,
        CHECK ((resolution='empty' AND user_id IS NULL AND membership_id IS NULL
                AND person_key IS NULL AND label IS NULL AND telegram_id IS NULL)
            OR (resolution!='empty' AND user_id IS NOT NULL AND person_key IS NOT NULL AND label IS NOT NULL)),
        FOREIGN KEY (service_id, version_id) REFERENCES plan_versions(service_id, version_id),
        FOREIGN KEY (version_id, source_day) REFERENCES plan_days(version_id, source_day),
        FOREIGN KEY (service_id, issue_id) REFERENCES issues(service_id, issue_id),
        FOREIGN KEY (service_id, membership_id, user_id)
            REFERENCES memberships(service_id, membership_id, user_id),
        UNIQUE (version_id, source_day, issue_id, position),
        UNIQUE (service_id, version_id, assignment_id)
    )""",
    """CREATE INDEX IF NOT EXISTS assignments_event
        ON assignments(service_id, issue_id, starts_on, ends_on)""",
    "CREATE INDEX IF NOT EXISTS assignments_user ON assignments(user_id, starts_on)",
    """CREATE TABLE IF NOT EXISTS identity_plan_review (
        review_id INTEGER PRIMARY KEY AUTOINCREMENT,
        version_id INTEGER NOT NULL REFERENCES plan_versions(version_id),
        assignment_id INTEGER REFERENCES assignments(assignment_id),
        reason TEXT NOT NULL,
        resolved_at TEXT,
        UNIQUE (version_id, assignment_id, reason)
    )""",
    """CREATE TABLE IF NOT EXISTS assignment_changes (
        change_id INTEGER PRIMARY KEY AUTOINCREMENT,
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        service_id TEXT NOT NULL,
        plan_id INTEGER NOT NULL,
        issue_id INTEGER NOT NULL,
        previous_version_id INTEGER,
        version_id INTEGER NOT NULL,
        before_id INTEGER,
        after_id INTEGER,
        action TEXT NOT NULL CHECK (action IN ('add','remove','change')),
        CHECK ((action='add' AND before_id IS NULL AND after_id IS NOT NULL)
            OR (action='remove' AND before_id IS NOT NULL AND after_id IS NULL)
            OR (action='change' AND before_id IS NOT NULL AND after_id IS NOT NULL)),
        CHECK (before_id IS NULL OR previous_version_id IS NOT NULL),
        FOREIGN KEY (service_id, plan_id) REFERENCES plans(service_id, plan_id),
        FOREIGN KEY (service_id, issue_id) REFERENCES issues(service_id, issue_id),
        FOREIGN KEY (service_id, version_id) REFERENCES plan_versions(service_id, version_id),
        FOREIGN KEY (service_id, previous_version_id, before_id)
            REFERENCES assignments(service_id, version_id, assignment_id),
        FOREIGN KEY (service_id, version_id, after_id)
            REFERENCES assignments(service_id, version_id, assignment_id)
    )""",
    "CREATE INDEX IF NOT EXISTS assignment_changes_operation ON assignment_changes(operation_id)",
    "CREATE INDEX IF NOT EXISTS assignment_changes_plan ON assignment_changes(service_id, plan_id, change_id)",
)


def create_schema(db: sqlite3.Connection) -> None:
    _check_transaction(db)
    for statement in _DDL:
        db.execute(statement)
    for table in sorted(TABLES - {"plan_heads", "identity_plan_review"}):
        for action in ("UPDATE", "DELETE"):
            db.execute(
                f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} BEFORE {action} ON {table} "
                "BEGIN SELECT RAISE(ABORT, 'Immutable plan history'); END"
            )


def migrate_assignment_key(db: sqlite3.Connection) -> None:
    """Rebuild the authenticated old schema in the caller's migration transaction."""
    from . import identity_delivery

    _check_transaction(db)
    if db.execute(
        "SELECT 1 FROM assignments GROUP BY version_id, source_day, issue_id, position "
        "HAVING count(*) > 1 LIMIT 1"
    ).fetchone():
        raise sqlite3.IntegrityError("Неоднозначные позиции назначений. Требуется проверка истории.")

    # Keep FK enforcement on throughout. Stage all three referencing tables
    # before dropping the parent, then restore the same IDs in dependency order.
    tables = ("assignments", "assignment_changes", "identity_plan_review", "replacements")
    for child, parent in db.execute(
        "SELECT s.name, f.\"table\" FROM sqlite_schema s JOIN pragma_foreign_key_list(s.name) f "
        "WHERE s.type='table'"
    ):
        if parent.lower() in tables and child not in tables:
            raise sqlite3.IntegrityError("Неизвестная ссылка на историю назначений.")
    counters = [tuple(row) for row in db.execute("SELECT rowid,name,seq FROM sqlite_sequence") if row[1] in tables]
    for table in reversed(tables):
        db.execute(f"CREATE TEMP TABLE saved_{table} AS SELECT * FROM main.{table}")
        db.execute(f"DROP TABLE main.{table}")
    create_schema(db)
    identity_delivery.create_schema(db)
    for table in tables:
        db.execute(f"INSERT INTO main.{table} SELECT * FROM temp.saved_{table}")
        db.execute(f"DROP TABLE temp.saved_{table}")
        db.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
    db.executemany("INSERT INTO sqlite_sequence(rowid,name,seq) VALUES (?,?,?)", counters)


def account_owner(db, service_id, telegram_id, at=None):
    """Return one observed owner and optional service membership at the given UTC instant."""
    if type(telegram_id) is not int or telegram_id <= 0:
        return None
    rows = db.execute(
        "SELECT a.user_id, x.membership_id FROM user_accounts a LEFT JOIN identity_sources x "
        "ON x.account_id=a.account_id AND x.service_id=:service AND "
        "((:at IS NULL AND x.retired_at IS NULL) OR (julianday(x.created_at)<=julianday(:at) "
        "AND (x.retired_at IS NULL OR julianday(:at)<julianday(x.retired_at)))) "
        "WHERE a.provider='telegram' AND a.external_id=:account AND "
        "((:at IS NULL AND a.valid_to IS NULL) OR (julianday(a.valid_from)<=julianday(:at) "
        "AND (a.valid_to IS NULL OR julianday(:at)<julianday(a.valid_to))))",
        {"service": service_id, "account": str(telegram_id), "at": at},
    )
    owners = {tuple(row) for row in rows}
    return owners.pop() if len(owners) == 1 else None


def _sources(db):
    """Retain the original serialized fields, including legacy shapes and missing values."""
    for row in db.execute("SELECT * FROM schedule_plans ORDER BY service_id, month"):
        key = row["service_id"], row["month"]
        yield (*key, "draft"), {k: row[k] for k in (
            "source", "run_id", "dates_json", "tasks_json", "slots_json", "days_json",
            "last_served_json", "editor_owners_json", "editor_draft", "updated_at",
        )}
        if row["approved_json"] is not None:
            approved = {k: row[k] for k in (
                "approved_json", "approved_tasks_json", "approved_days_json", "approved_slot_days_json",
                "approved_fixed_days_json", "served_offsets_json", "approved_one_off_json",
                "approved_exceptions_json", "approval_warnings_json", "approved_at", "approved_by",
            )}
            yield (*key, "approved"), approved
        if any(row[k] is not None for k in (
            "message_id", "message_ids_json", "additional_publication_json", "baseline_json",
        )):
            publication = {k: row[k] for k in (
                "baseline_json", "telegram_approved_at", "telegram_publication_signature",
                "chat_id", "thread_id", "message_id", "message_ids_json",
            )}
            # A legacy message can predate baseline_json. Only the exact
            # published approval can supply its missing snapshot.
            if (row["baseline_json"] is None and row["approved_json"] is not None
                    and row["approved_at"] and row["telegram_approved_at"] == row["approved_at"]):
                publication.update(approved)
            # A cancelled approval retains chat message references for replacement.
            # identity_delivery keeps them even when there is no provable snapshot.
            if row["baseline_json"] is not None or "approved_json" in publication:
                yield (*key, "telegram"), publication
    for row in db.execute("SELECT * FROM max_schedule_publications ORDER BY service_id, month"):
        yield (row["service_id"], row["month"], "max"), {
            "signature": row["signature"], "assignments_json": row["assignments_json"],
        }


def _snapshot(kind, source):
    def load(field, default=None):
        raw = source.get(field + "_json")
        return json.loads(raw) if raw is not None else default

    if kind == "telegram" and "approved_json" not in source:
        first = load("baseline", {})
        return first.get("last_telegram") or first
    if kind == "max":
        # MAX exports names on actual dates. No source Sunday or owner is encoded.
        return {"slots": load("assignments")}
    if kind == "draft":
        return {"slots": load("slots"), "tasks": load("tasks"), "days": load("days", {}),
                "approved_one_off": load("editor_owners", [])}
    return {
        "slots": load("approved"), "tasks": load("approved_tasks", []),
        "days": load("approved_days", {}), "slot_days": load("approved_slot_days", {}),
        "fixed_days": load("approved_fixed_days", {}), "served": load("served_offsets"),
        "approved_one_off": load("approved_one_off", []), "exceptions": load("approved_exceptions", []),
    }


def _period(snapshot, day, task, key, *, single, personal=None, one_off=None):
    """Never use a current personal day to reconstruct an old approval."""
    name = task["name"]
    base = date.fromisoformat(day)
    window = task.get("window") or snapshot.get("window")
    fixed = snapshot.get("fixed_days", {}).get(day, {}).get(name, {}).get(key)
    frozen = snapshot.get("slot_days", {}).get(day, {}).get(name, {}).get(key)
    overrides = snapshot.get("days", {}).get(day, {})
    explicit = overrides.get(task_day_key(str(key), name), overrides.get(key))
    # For flexible approvals slot_days records the reminder date, usually
    # the start of the window. Only fixed_days narrows that window to a day.
    if window and "fixed_days" in snapshot:
        if len(window) != 2:
            raise ValueError("Invalid assignment window")
        if fixed is not None or frozen == window[0]:
            frozen = fixed
    if frozen is None and not window and one_off is not None:
        frozen = (date.fromisoformat(one_off) - base).days
    offset = next((v for v in (frozen, explicit, task.get("day"), personal) if v is not None), None)
    if offset is None and window:
        start, end = window
    else:
        if offset is None and single and snapshot.get("served") is not None:
            offset = snapshot["served"].get(day, {}).get(key, 0)
        start = end = offset if offset is not None else task.get("default_day") or 0
    if type(start) is not int or type(end) is not int or start > end:
        raise ValueError("Invalid schedule period")
    return (base + timedelta(days=start)).isoformat(), (base + timedelta(days=end)).isoformat()


def _issues(db, service, month, kind, source, snapshot):
    if kind == "telegram" and "approved_json" in source:
        kind = "approved"
    table, field = {
        "draft": ("schedule_plans", "slots_json"),
        "approved": ("schedule_plans", "approved_json"),
        "telegram": ("schedule_plans", "baseline_json"),
        "max": ("max_schedule_publications", "assignments_json"),
    }[kind]
    result = {}
    for name in {name for slots in snapshot["slots"].values() for name in slots}:
        found = db.execute(
            "SELECT issue_id FROM identity_sources WHERE service_id=? AND source_table=? "
            "AND source_key=? AND issue_id IS NOT NULL AND retired_at IS NULL",
            (service, table, _json([month, field, name])),
        ).fetchone()
        if found is None:
            raise ValueError("Missing assignment task crosswalk")
        result[name] = found[0]
    return result


def require_current_tasks(db, service, month, task_names):
    """A retained monthly label cannot identify a second generation of the same task."""
    for name in set(task_names):
        # A first approval can already have a new crosswalk while its draft
        # still points to the original task. Check both live streams together.
        if db.execute(
            "SELECT 1 FROM identity_sources x JOIN issues i ON i.service_id=x.service_id "
            "AND i.name=? AND i.state!='historical' AND i.issue_id!=x.issue_id "
            "WHERE x.service_id=? AND x.source_table='schedule_plans' AND x.retired_at IS NULL "
            "AND x.source_key IN (?,?) LIMIT 1",
            (name, service, _json([month, "slots_json", name]), _json([month, "approved_json", name])),
        ).fetchone():
            # At commit the publication may already be in Telegram. Signal a
            # definite rejection so publish can roll back its new messages.
            from .service_registry import StaleDraftRefresh
            raise StaleDraftRefresh(
                "В графике за этот месяц есть прежняя задача с таким названием. "
                "Уточните задачу перед сохранением."
            )


def _rows(snapshot, issues):
    tasks = {}
    for i, task in enumerate(snapshot.get("tasks", [])):
        if isinstance(task, str):
            task = {"name": task}
        tasks[task["name"]] = (i, task)
    owners = {}
    for item in snapshot.get("approved_one_off", []):
        marker = item["sunday"], item["task"], item["key"]
        if marker in owners and owners[marker] != item:
            raise ValueError("Conflicting owners for one assignment")
        owners[marker] = item
    for day, slots in snapshot["slots"].items():
        date.fromisoformat(day)
        counts = Counter(key for keys in slots.values() for key in keys)
        for name, keys in slots.items():
            task_index, task = tasks.setdefault(name, (len(tasks), {"name": name}))
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                raise ValueError("Invalid assignment list")
            for pos, key in enumerate(keys or [None]):
                owner = owners.get((day, name, key), {})
                exceptions = [
                    e for e in snapshot.get("exceptions", [])
                    if e["day"] == day and e["person"] == key and (e["task"] == name or name in e.get("roles", ()))
                ]
                accounts = {e.get("telegram_id") for e in (owner, *exceptions)} - {None}
                if len(accounts) > 1 or any(type(a) is not int or not 0 < a < 2**63 for a in accounts):
                    raise ValueError("Invalid assignment owner")
                account = next(iter(accounts), None)
                if key is not None and not isinstance(owner.get("name", key), str):
                    raise ValueError("Invalid assignment label")
                yield {
                    "source_day": day, "task_name": name, "issue_id": issues[name],
                    "task_position": task_index, "position": pos, "person_key": key,
                    "label": owner.get("name", key), "telegram_id": account,
                    "exceptions_json": _json(exceptions) if exceptions else None,
                    "task": task, "single": counts[key] == 1, "one_off": owner.get("date"),
                }


def _prior(db, version):
    rows = defaultdict(deque)
    if version is not None:
        for row in db.execute("SELECT * FROM assignments WHERE version_id=? ORDER BY assignment_id", (version,)):
            rows[row["source_day"], row["issue_id"], row["person_key"]].append(row)
    return rows


def _identity(db, service, row, prior, *, at, live):
    key, account = row["person_key"], row["telegram_id"]
    if key is None:
        return None, None, "empty", None
    if prior and (account is None or account == prior["telegram_id"]):
        row["telegram_id"] = prior["telegram_id"]
        return prior["user_id"], prior["membership_id"], prior["resolution"], prior["personal_day"]
    owner = None
    personal = None
    if account is not None and (at or live):
        owner = account_owner(db, service, account, at)
    elif live:
        # Only a new assignment can refer to a current planner key. Require
        # a verified crosswalk, service eligibility and a unique active owner.
        candidates = db.execute(
            "SELECT DISTINCT m.user_id,m.membership_id,a.external_id,m.day_offset FROM memberships m "
            "JOIN identity_sources x ON x.membership_id=m.membership_id AND x.retired_at IS NULL "
            "JOIN user_accounts a ON x.account_id=a.account_id AND a.valid_to IS NULL AND a.provider='telegram' "
            "JOIN membership_issues l ON l.membership_id=m.membership_id AND l.origin!='same_week' "
            "WHERE m.service_id=? AND m.state='active' AND l.issue_id=? "
            "AND (m.local_name=? OR m.local_name || ' · ' || a.external_id=?) "
            "AND NOT EXISTS (SELECT 1 FROM identity_review r WHERE r.source_id=x.source_id "
            "AND r.resolved_at IS NULL)", (service, row["issue_id"], key, key),
        ).fetchall()
        if len(candidates) == 1:
            user, member, account, personal = candidates[0]
            if at is None or account_owner(db, service, int(account), at) == (user, member):
                owner = user, member
                row["telegram_id"] = int(account)
    if owner:
        if live and owner[1] and personal is None:
            personal = db.execute("SELECT day_offset FROM memberships WHERE membership_id=?", (owner[1],)).fetchone()[0]
        return owner[0], owner[1], "verified", personal
    user = db.execute("INSERT INTO users(display_name, state) VALUES (?, 'review')", (row["label"],)).lastrowid
    return user, None, "review", None


def _copied_assignments(db, key, source, snapshot):
    """Carry IDs only across a demonstrable approval or publication of the same slots."""
    service, month, kind = key
    origin = {"approved": "draft", "telegram": "approved"}.get(kind)
    if not origin:
        return _prior(db, None)
    row = db.execute(
        "SELECT h.version_id,v.source_json FROM plans p JOIN plan_heads h USING(plan_id) "
        "JOIN plan_versions v USING(version_id) WHERE p.service_id=? AND p.month=? AND h.kind=?",
        (service, month, origin),
    ).fetchone()
    if not row:
        return _prior(db, None)
    original = json.loads(row["source_json"])
    if kind == "telegram" and (not source["telegram_approved_at"]
                               or source["telegram_approved_at"] != original["approved_at"]):
        return _prior(db, None)
    field = "slots_json" if origin == "draft" else "approved_json"
    if original[field] is None or json.loads(original[field]) != snapshot["slots"]:
        return _prior(db, None)
    return _prior(db, row["version_id"])


def _insert_assignments(db, key, version, previous, source, baseline, edited_members):
    service, _, kind = key
    snapshot = _snapshot(kind, source)
    issues = _issues(db, *key, source, snapshot)
    prior = _prior(db, previous)
    copied = _prior(db, None) if baseline else _copied_assignments(db, key, source, snapshot)
    at = source.get("approved_at") or source.get("telegram_approved_at")
    live = not baseline and kind in ("draft", "approved")
    if kind == "draft" and baseline:
        at = source["updated_at"]
    for pos, day in enumerate(snapshot["slots"]):
        db.execute("INSERT INTO plan_days(version_id,source_day,position) VALUES (?,?,?)", (version, day, pos))
    for row in _rows(snapshot, issues):
        day = row["source_day"]
        person = row["person_key"]
        marker = day, row["issue_id"], person
        old, linked = prior[marker], copied[marker]
        retained = old.popleft() if old else None
        original = linked.popleft() if linked else None
        # A proven reassignment in the submitted draft wins over an older
        # approval with the same spelling. A rebind alone is not a reassignment.
        owner = original if original and original["resolution"] == "verified" else retained or original
        user, member, resolution, personal = _identity(
            db, service, row, owner, at=at, live=live,
        )
        if kind == "draft" and resolution == "verified":
            personal = _personal_day(db, service, user, member, row["telegram_id"], personal, edited_members)
        start, end = _period(snapshot, day, row["task"], person, single=row["single"],
                             personal=personal, one_off=row["one_off"])
        row.update(
            service_id=service, version_id=version, user_id=user, membership_id=member,
            resolution=resolution, sunday=None if kind == "max" or date.fromisoformat(day).weekday() != 6 else day,
            starts_on=start, ends_on=end, personal_day=personal,
        )
        assignment = db.execute(
            "INSERT INTO assignments(service_id,version_id,source_day,sunday,starts_on,ends_on,issue_id,"
            "task_name,task_position,position,person_key,label,telegram_id,user_id,membership_id,"
            "resolution,exceptions_json,personal_day) VALUES (:service_id,:version_id,:source_day,:sunday,"
            ":starts_on,:ends_on,:issue_id,:task_name,:task_position,:position,:person_key,:label,"
            ":telegram_id,:user_id,:membership_id,:resolution,:exceptions_json,:personal_day)", row,
        ).lastrowid
        if resolution == "review":
            db.execute(
                "INSERT INTO identity_plan_review(version_id,assignment_id,reason) VALUES (?,?,'unknown_owner')",
                (version, assignment),
            )
    return issues


def _record_changes(db, operation, service, plan, previous, version):
    """Match people inside a task. Removing the first slot must not reassign its neighbours."""
    before = _prior(db, previous)
    after = _prior(db, version)
    fields = ("user_id", "starts_on", "ends_on", "task_position", "position", "label", "exceptions_json")
    for key in sorted(before.keys() | after.keys(), key=lambda k: (k[0], k[1], k[2] or "")):
        if key[2] is None:  # Vacancies are part of the layout, not a personnel change.
            continue
        left, right = before[key], after[key]
        while left or right:
            old = left.popleft() if left else None
            new = right.popleft() if right else None
            if old and new and all(old[f] == new[f] for f in fields):
                continue
            action = "add" if not old else "remove" if not new else "change"
            db.execute(
                "INSERT INTO assignment_changes(operation_id,service_id,plan_id,issue_id,previous_version_id,"
                "version_id,before_id,after_id,action) VALUES (?,?,?,?,?,?,?,?,?)",
                (operation, service, plan, key[1], previous, version,
                 old and old["assignment_id"], new and new["assignment_id"], action),
            )


def _heads(db):
    return {
        (service, month, kind): (plan, version, source)
        for service, month, kind, plan, version, source in db.execute(
            "SELECT p.service_id,p.month,h.kind,p.plan_id,h.version_id,v.source_json "
            "FROM plans p JOIN plan_heads h USING(plan_id) JOIN plan_versions v USING(version_id)"
        )
    }


_INVALID_SOURCE = (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError)


def _personal_day(db, service, user, member, account, fallback, edited_members):
    if not member:
        return fallback
    current = db.execute(
        "SELECT day_offset FROM memberships WHERE membership_id=? AND user_id=? AND service_id=? AND state='active'",
        (member, user, service),
    ).fetchone()
    if not current or current[0] == fallback:
        return fallback
    if account_owner(db, service, account) != (user, member):
        if member not in edited_members:
            return fallback
        from .personal_delivery import draft_owner_accounts

        chain = draft_owner_accounts(db, account)
        if len(chain) < 2 or account_owner(db, service, chain[0]) != (user, member):
            return fallback
    return current[0]


def _days_changed(db, version, edited_members=()):
    for service, user, member, account, prior in db.execute(
        "SELECT DISTINCT a.service_id,a.user_id,a.membership_id,a.telegram_id,a.personal_day "
        "FROM assignments a JOIN memberships m USING(membership_id) "
        "WHERE a.version_id=? AND a.resolution='verified' AND a.personal_day IS NOT m.day_offset",
        (version,),
    ):
        if _personal_day(db, service, user, member, account, prior, edited_members) != prior:
            return True
    return False


def _unchanged(kind, raw, previous):
    if raw == previous:
        return True
    if not raw or not previous or kind != "draft":
        return False
    # The timestamp also changes on unrelated edits. Keep the date of the
    # original observation without appending an identical draft on replay.
    old, new = json.loads(previous), json.loads(raw)
    old.pop("updated_at", None)
    new.pop("updated_at", None)
    return old == new


def sync(db: sqlite3.Connection, operation_id: str, baseline: bool = False) -> None:
    """Append changed streams only. A null source records deletion without losing the last version."""
    _check_transaction(db)
    # A previous release kept the original day after a Telegram change.
    # Attribute a new version to the actual day edit, never to startup or an
    # unrelated operation. The relationship projection runs first.
    edited_members = {row[0] for row in db.execute(
        "SELECT json_extract(after_json,'$.membership_id') FROM identity_relation_changes "
        "WHERE operation_id=? AND relation='membership_aliases' AND action='update' "
        "AND json_extract(before_json,'$.day_offset') IS NOT json_extract(after_json,'$.day_offset')",
        (operation_id,),
    )} if getattr(db, "projected", False) else set()
    heads = _heads(db)
    sources = dict(_sources(db))
    for key in dict.fromkeys((*sources, *heads)):
        service, month, kind = key
        source = sources.get(key)
        raw = _json(source) if source is not None else None
        plan, previous, old = heads.get(key, (None, None, None))
        recalculated = key == getattr(db, "recalculated_draft", None)
        if not recalculated and _unchanged(kind, raw, old) and not (
            kind == "draft" and _days_changed(db, previous, edited_members)
        ):
            continue
        if plan is None:
            current = db.execute(
                "SELECT plan_id FROM plans WHERE service_id=? AND month=?", (service, month),
            ).fetchone()
            plan = current[0] if current else db.execute(
                "INSERT INTO plans(service_id, month) VALUES (?, ?)", (service, month),
            ).lastrowid
            previous = db.execute(
                "SELECT max(version_id) FROM plan_versions WHERE plan_id=? AND kind=?", (plan, kind),
            ).fetchone()[0]
        version = db.execute(
            "INSERT INTO plan_versions(plan_id,service_id,kind,operation_id,previous_version_id,"
            "source_json,baseline) VALUES (?,?,?,?,?,?,?)",
            (plan, service, kind, operation_id, previous, raw, int(baseline)),
        ).lastrowid
        valid = True
        if source is None:
            db.execute("DELETE FROM plan_heads WHERE plan_id=? AND kind=?", (plan, kind))
        else:
            db.execute("SAVEPOINT normalize_plan")
            try:
                issues = _insert_assignments(db, key, version, previous, source, baseline, edited_members)
            except _INVALID_SOURCE:
                db.execute("ROLLBACK TO normalize_plan")
                valid = False
                db.execute(
                    "INSERT INTO identity_plan_review(version_id,reason) VALUES (?,'invalid_snapshot')", (version,),
                )
            else:
                # Reject an ambiguous write atomically. It is not a malformed
                # historical snapshot that can be retained for later review.
                if not baseline and kind in ("draft", "approved"):
                    require_current_tasks(db, service, month, issues)
            db.execute("RELEASE normalize_plan")
            db.execute(
                "INSERT INTO plan_heads(plan_id,kind,version_id) VALUES (?,?,?) "
                "ON CONFLICT(plan_id,kind) DO UPDATE SET version_id=excluded.version_id",
                (plan, kind, version),
            )
        if valid and not baseline:
            _record_changes(db, operation_id, service, plan, previous, version)


def _slots(db, version):
    if db.execute(
        "SELECT 1 FROM identity_plan_review WHERE version_id=? AND reason='invalid_snapshot'", (version,),
    ).fetchone():
        return None
    slots = {day: {} for day, in db.execute(
        "SELECT source_day FROM plan_days WHERE version_id=? ORDER BY position", (version,),
    )}
    for day, name, key in db.execute(
        "SELECT source_day, task_name, person_key FROM assignments WHERE version_id=? "
        "ORDER BY task_position, position", (version,),
    ):
        people = slots[day].setdefault(name, [])
        if key is not None:
            people.append(key)
    return slots


def read_slots(db, service_id, month, kind):
    """Read the selected stream in the caller's snapshot, without consulting the roster."""
    head = db.execute(
        "SELECT h.version_id FROM plans p JOIN plan_heads h USING(plan_id) "
        "WHERE p.service_id=? AND p.month=? AND h.kind=?", (service_id, month, kind),
    ).fetchone()
    return _slots(db, head[0]) if head else None


def discrepancies(db):
    """Compare every current source, including empty days and repeated person keys, without writing."""
    heads = _heads(db)
    result = []
    for key, source in _sources(db):
        service, month, kind = key
        _, version, raw = heads.pop(key, (None, None, None))
        reason = None
        if not version or not _unchanged(kind, _json(source), raw):
            reason = "missing_or_stale_version"
        elif kind == "draft" and _days_changed(db, version):
            reason = "personal_day"
        else:
            try:
                snapshot = _snapshot(kind, source)
                if _slots(db, version) != snapshot["slots"]:
                    reason = "slots"
                else:
                    actual = db.execute(
                        "SELECT * FROM assignments WHERE version_id=? ORDER BY assignment_id", (version,),
                    ).fetchall()
                    rows = list(_rows(snapshot, _issues(db, *key, source, snapshot)))
                    if len(rows) != len(actual):
                        reason = "count"
                    for row, item in zip(rows, actual):
                        span = _period(snapshot, row["source_day"], row["task"], row["person_key"],
                                       single=row["single"], personal=item["personal_day"], one_off=row["one_off"])
                        if span != (item["starts_on"], item["ends_on"]):
                            reason = "dates"
                        if (any(item[f] != row[f] for f in ("issue_id", "task_position", "position",
                                                            "label", "exceptions_json"))
                                or row["telegram_id"] and row["telegram_id"] != item["telegram_id"]):
                            reason = "assignment"
            except _INVALID_SOURCE:
                reason = "invalid_snapshot"
        if reason:
            result.append({"service_id": service, "month": month, "kind": kind, "reason": reason})
    for service, month, kind in heads:
        result.append({"service_id": service, "month": month, "kind": kind, "reason": "extra_version"})
    return result

"""Additive identity catalog. The caller owns the transaction and migration journal.

Only current numeric Telegram bindings are evidence of a shared account. This
snapshot is never a source of permissions, deliveries or historical assignments.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict


_DDL = (
    """CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY AUTOINCREMENT,
        display_name TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'inactive', 'review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS user_accounts (
        account_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(user_id),
        provider TEXT NOT NULL CHECK (length(trim(provider)) > 0),
        external_id TEXT NOT NULL CHECK (length(trim(external_id)) > 0),
        valid_from TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        valid_to TEXT,
        verification_source TEXT NOT NULL,
        CHECK (provider != 'telegram' OR (CAST(external_id AS INTEGER) > 0
               AND CAST(CAST(external_id AS INTEGER) AS TEXT) = external_id)),
        CHECK (valid_to IS NULL OR valid_to >= valid_from),
        UNIQUE (user_id, account_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS user_accounts_active
        ON user_accounts(provider, external_id) WHERE valid_to IS NULL""",
    """CREATE TABLE IF NOT EXISTS memberships (
        membership_id INTEGER PRIMARY KEY AUTOINCREMENT,
        service_id TEXT NOT NULL REFERENCES services(id),
        user_id INTEGER NOT NULL REFERENCES users(user_id),
        local_name TEXT NOT NULL,
        day_offset INTEGER CHECK (day_offset BETWEEN -6 AND 6),
        month_min INTEGER CHECK (month_min >= 0),
        month_max INTEGER CHECK (month_max >= 0 AND month_max >= month_min),
        state TEXT NOT NULL CHECK (state IN ('active', 'inactive', 'review')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (service_id, membership_id),
        UNIQUE (service_id, membership_id, user_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS memberships_active
        ON memberships(service_id, user_id) WHERE state = 'active'""",
    "CREATE INDEX IF NOT EXISTS memberships_user ON memberships(user_id)",
    """CREATE TABLE IF NOT EXISTS issues (
        issue_id INTEGER PRIMARY KEY AUTOINCREMENT,
        service_id TEXT NOT NULL REFERENCES services(id),
        name TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('active', 'disabled', 'historical')),
        implicit INTEGER NOT NULL DEFAULT 0 CHECK (implicit IN (0, 1)),
        position INTEGER,
        people_needed INTEGER CHECK (people_needed > 0),
        people_max INTEGER CHECK (people_max >= people_needed),
        day_offset INTEGER CHECK (day_offset BETWEEN -6 AND 6),
        same_week INTEGER CHECK (same_week IN (0, 1)),
        difficulty INTEGER CHECK (difficulty BETWEEN 1 AND 3),
        show_schedule_label INTEGER CHECK (show_schedule_label IN (0, 1)),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (service_id, issue_id)
    )""",
    """CREATE TABLE IF NOT EXISTS membership_issues (
        service_id TEXT NOT NULL,
        membership_id INTEGER NOT NULL,
        issue_id INTEGER NOT NULL,
        origin TEXT NOT NULL CHECK (origin IN ('roster', 'contact', 'same_week', 'implicit')),
        PRIMARY KEY (service_id, membership_id, issue_id, origin),
        FOREIGN KEY (service_id, membership_id) REFERENCES memberships(service_id, membership_id),
        FOREIGN KEY (service_id, issue_id) REFERENCES issues(service_id, issue_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS membership_issues_issue ON membership_issues(service_id, issue_id)",
    """CREATE TABLE IF NOT EXISTS identity_sources (
        source_id INTEGER PRIMARY KEY AUTOINCREMENT,
        -- Source history may refer to a removed service. Any mapped task or
        -- membership must still belong to this exact service via the FKs below.
        service_id TEXT NOT NULL,
        source_table TEXT NOT NULL,
        source_key TEXT NOT NULL,
        source_version TEXT NOT NULL,
        source_json TEXT NOT NULL,
        user_id INTEGER REFERENCES users(user_id),
        account_id INTEGER,
        membership_id INTEGER,
        issue_id INTEGER,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        retired_at TEXT,
        -- A nullable component bypasses a composite foreign key in SQLite.
        CHECK ((user_id IS NOT NULL AND membership_id IS NOT NULL) OR
               (user_id IS NULL AND account_id IS NULL AND membership_id IS NULL)),
        FOREIGN KEY (user_id, account_id) REFERENCES user_accounts(user_id, account_id),
        FOREIGN KEY (service_id, membership_id, user_id)
            REFERENCES memberships(service_id, membership_id, user_id),
        FOREIGN KEY (service_id, issue_id) REFERENCES issues(service_id, issue_id),
        UNIQUE (service_id, source_table, source_key, source_version)
    )""",
    "CREATE INDEX IF NOT EXISTS identity_sources_account ON identity_sources(user_id, account_id)",
    "CREATE INDEX IF NOT EXISTS identity_sources_membership ON identity_sources(service_id, membership_id, user_id)",
    "CREATE INDEX IF NOT EXISTS identity_sources_issue ON identity_sources(service_id, issue_id)",
    """CREATE INDEX IF NOT EXISTS identity_sources_latest
        ON identity_sources(service_id, source_table, source_key, source_id DESC)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS identity_sources_current
        ON identity_sources(service_id, source_table, source_key) WHERE retired_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS identity_review (
        review_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id INTEGER NOT NULL REFERENCES identity_sources(source_id),
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        resolved_at TEXT,
        UNIQUE (source_id, reason)
    )""",
)


def _check_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction or not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise sqlite3.ProgrammingError("Identity migration requires a transaction and foreign keys")


def create_catalog(conn: sqlite3.Connection) -> None:
    """Create the catalog without committing the caller's migration transaction."""
    _check_transaction(conn)
    for sql in _DDL:
        conn.execute(sql)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(conn, service, table, key, data, *, user=None, account=None, membership=None,
            issue=None, reasons=()):
    """Each source revision has one crosswalk. A reviewed item stays reviewed on retry."""
    payload = _json(data)
    prior = _previous(conn, service, table, key)
    if (prior and prior["retired_at"] is None and prior["source_json"] == payload and prior["user_id"] == user
            and prior["account_id"] == account and prior["membership_id"] == membership
            and prior["issue_id"] == issue):
        source = prior["source_id"]
    else:
        # A -> B -> A and an account reappearing after an observed gap are
        # new revisions even when the legacy fields match the first snapshot.
        version = _digest((prior["source_version"] if prior else "") + payload)
        if prior and prior["retired_at"] is None:
            conn.execute("UPDATE identity_sources SET retired_at=CURRENT_TIMESTAMP WHERE source_id=?",
                         (prior["source_id"],))
        source = conn.execute(
            "INSERT INTO identity_sources(service_id, source_table, source_key, source_version, "
            "source_json, user_id, account_id, membership_id, issue_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (service, table, _json(key), version, payload, user, account, membership, issue),
        ).lastrowid
        if (membership is not None and prior and prior["retired_at"] is None
                and prior["membership_id"] == membership and prior["account_id"] == account):
            # These transitions are detectable only on the first observation.
            # Editing a day or limit does not confirm the new identity.
            conn.execute(
                "INSERT INTO identity_review(source_id, reason) SELECT ?, reason FROM identity_review "
                "WHERE source_id=? AND resolved_at IS NULL AND reason IN ('account_changed','unverified_rejoin')",
                (source, prior["source_id"]),
            )
    for reason in reasons:
        conn.execute(
            "INSERT INTO identity_review(source_id, reason) SELECT ?,? WHERE NOT EXISTS "
            "(SELECT 1 FROM identity_review WHERE source_id=? AND reason=?)",
            (source, reason, source, reason),
        )
    return source


def _previous(conn, service, table, key):
    return conn.execute(
        "SELECT * FROM identity_sources WHERE service_id=? AND source_table=? AND source_key=? "
        "ORDER BY source_id DESC LIMIT 1", (service, table, _json(key)),
    ).fetchone()


def _catalog_issues(conn):
    """Retain the catalog ID across updates, including disabled tasks and implicit services."""
    issues = {}
    seen = set()
    stored = {}
    if any(r[1] == "issue_id" for r in conn.execute("PRAGMA table_info(service_tasks)")):
        for sid, label, identifier in conn.execute("SELECT service_id,name,issue_id FROM service_tasks"):
            if (sid, label) in stored:
                raise ValueError("Неоднозначная задача каталога.")
            stored[sid, label] = identifier
    rows = conn.execute(
        "SELECT service_id, name, position, enabled, people_needed, people_max, day_offset, "
        "same_week, difficulty, show_schedule_label, 0 AS implicit FROM service_tasks "
        "UNION ALL SELECT s.id, s.name, 0, 1-s.archived, COALESCE(r.people_needed, 1), "
        "r.people_max, NULL, 0, 1, 0, 1 FROM services s "
        "LEFT JOIN readiness_settings r ON r.service_id=s.id "
        "WHERE NOT EXISTS (SELECT 1 FROM service_tasks t WHERE t.service_id=s.id) "
        "ORDER BY service_id, name"
    )
    for row in rows:
        service, name = row["service_id"], row["name"]
        table, key = ("services", [service]) if row["implicit"] else ("service_tasks", [name])
        previous = _previous(conn, service, table, key)
        saved = stored.get((service, name))
        if saved is not None and (not previous or previous["retired_at"] or previous["issue_id"] != saved):
            raise ValueError("Нарушена связь задачи со справочником.")
        state = "active" if row["enabled"] else "disabled"
        values = {**dict(row), "state": state}
        if previous and previous["retired_at"] is None:
            issue = previous["issue_id"]
            if previous["source_json"] != _json(dict(row)):
                conn.execute(
                    "UPDATE issues SET name=:name, state=:state, position=:position, people_needed=:people_needed, "
                    "people_max=:people_max, day_offset=:day_offset, same_week=:same_week, difficulty=:difficulty, "
                    "show_schedule_label=:show_schedule_label WHERE issue_id=:issue_id",
                    {**values, "issue_id": issue},
                )
        else:
            issue = conn.execute(
                "INSERT INTO issues(service_id, name, state, implicit, position, people_needed, "
                "people_max, day_offset, same_week, difficulty, show_schedule_label) "
                "VALUES (:service_id,:name,:state,:implicit,:position,:people_needed,:people_max,"
                ":day_offset,:same_week,:difficulty,:show_schedule_label)", values,
            ).lastrowid
        issues[service, name] = issue
        seen.add(_record(conn, service, table, key, dict(row), issue=issue))
    for row in conn.execute(
        "SELECT source_id, issue_id FROM identity_sources WHERE retired_at IS NULL "
        "AND source_table IN ('services','service_tasks')"
    ).fetchall():
        if row["source_id"] not in seen:
            conn.execute("UPDATE issues SET state='historical' WHERE issue_id=?", (row["issue_id"],))
            conn.execute("UPDATE identity_sources SET retired_at=CURRENT_TIMESTAMP WHERE source_id=?",
                         (row["source_id"],))
    return issues


_DIRECT_TASK_SOURCES = (
    "service_replacements", "service_replacement_history", "replacement_polls",
    "service_confirmations", "user_reminder_texts", "group_reminders", "username_bindings",
)
_TASK_SNAPSHOTS = (
    ("service_members", ("name",), {"tasks_json": "list", "week_tasks_json": "list"}),
    ("username_bindings", ("name", "task"), {"tasks_json": "list"}),
    ("service_task_dependencies", ("task",), {"anchors_json": "list"}),
    ("readiness_runs", ("id",), {"options_json": "poll"}),
    ("admin_report_messages", ("event_date", "admin_id"), {"assignments_json": "report"}),
    ("max_schedule_publications", ("month",), {"assignments_json": "slots"}),
    ("max_chat_schedule_history", ("chat_id", "month"), {"assignments_json": "slots"}),
    ("schedule_plans", ("month",), {
        "tasks_json": "tasks", "approved_tasks_json": "tasks", "slots_json": "slots",
        "approved_json": "slots", "baseline_json": "baseline",
        "approved_slot_days_json": "slots", "approved_fixed_days_json": "slots",
    }),
)


def legacy_task_keys(conn):
    # initialize() may synchronize the old projection before the authenticated
    # migration runs. Keep its aggregate keys until the v2 journal entry.
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='identity_migrations'"
    ).fetchone() and conn.execute("SELECT MAX(version) FROM identity_migrations").fetchone()[0] == 1)


_SCOPED_TASK_KEYS = {
    "replacement_polls": "poll_id",
    "service_replacements": "event_date",
    "service_replacement_history": "event_date",
    "service_confirmations": "event_date",
    "user_reminder_texts": "id",
    "username_bindings": "name",
}


def split_task_sources(conn):
    """Preserve v1's observed issue, even if the task label has since been reused."""
    _check_transaction(conn)
    for table, field in _SCOPED_TASK_KEYS.items():
        rows = conn.execute(
            f"SELECT DISTINCT p.service_id,p.{field},p.task,x.issue_id FROM {table} p "
            "JOIN identity_sources x ON x.service_id=p.service_id AND x.source_table=? "
            "AND x.retired_at IS NULL AND json_array_length(x.source_key)=1 "
            "AND json_extract(x.source_key,'$[0]')=p.task ORDER BY 1,2,3", (table,),
        ).fetchall()
        for service, locator, task, issue in rows:
            _record(conn, service, table, [locator, task], {"task": task}, issue=issue,
                    reasons=["unknown_service"] if issue is None else ())
    # Normal backfill retires the aggregate source and preserves its history.


def _task_references(conn, seen):
    """Read task keys only. Never assign a historical slot to today's owner of a label."""
    aggregate = legacy_task_keys(conn)
    for table in _DIRECT_TASK_SOURCES:
        if table in _SCOPED_TASK_KEYS and not aggregate:
            field = _SCOPED_TASK_KEYS[table]
            for service, locator, task in conn.execute(
                f"SELECT DISTINCT service_id,{field},task FROM {table} WHERE task!='' ORDER BY 1,3,2"
            ):
                yield service, table, [locator, task], task
            continue
        for row in conn.execute(
            f"SELECT DISTINCT service_id, task FROM {table} WHERE task IS NOT NULL AND task != '' "
            "ORDER BY service_id, task"
        ):
            yield row["service_id"], table, [row["task"]], row["task"]

    def names(kind, value):
        if kind == "tasks":
            if not isinstance(value, list):
                raise ValueError("Expected a task snapshot")
            for item in value:
                if isinstance(item, str):
                    yield item
                    continue
                yield item["name"]
                yield from names("list", item.get("requires_any", []))
        elif kind == "slots":
            for assignments in value.values():
                yield from assignments.keys()
        elif kind == "baseline":
            for snapshot in (value, value.get("last_telegram") or {}):
                yield from names("slots", snapshot.get("slots", {}))
                yield from names("slots", snapshot.get("slot_days", {}))
                yield from names("tasks", snapshot.get("tasks", []))
        elif kind == "report":
            from .admin_report import _is_range_assignments
            from .presentation import task_is_informational

            groups = value.values() if _is_range_assignments(value) else (value,)
            for group in groups:
                for task, info in group.items():
                    if not task_is_informational(info):
                        yield task
        elif kind == "poll":
            if not isinstance(value, list):
                raise ValueError("Expected poll options")
            for option in value:
                # Legacy options can be just dates.
                if isinstance(option, dict):
                    if option.get("task"):
                        yield option["task"]
                    yield from names("list", option.get("tasks", []))
        else:
            if not isinstance(value, list):
                raise ValueError("Expected a task list")
            yield from value

    for table, columns, fields in _TASK_SNAPSHOTS:
        primary = ", ".join(columns)
        for row in conn.execute(
            f"SELECT service_id, {primary}, {', '.join(fields)} FROM {table} ORDER BY service_id, {primary}"
        ):
            for field, kind in fields.items():
                raw = row[field]
                if raw is None:
                    continue
                key = [row[column] for column in columns] + [field]
                try:
                    tasks = set(names(kind, json.loads(raw)))
                    if any(not isinstance(task, str) or not task.strip() for task in tasks):
                        raise ValueError("Expected task names")
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    # Preserve a locator and checksum, not a second copy of the entire schedule.
                    seen.add(_record(conn, row["service_id"], table, key, {"digest": _digest(str(raw))},
                                     reasons=["invalid_task_snapshot"]))
                    continue
                for task in sorted(tasks):
                    yield row["service_id"], table, [*key, task], task


def _issue_for(conn, issues, service, name):
    if (service, name) in issues:
        return issues[service, name]
    previous = _previous(conn, service, "historical_task", [name])
    if previous:
        issue = previous["issue_id"]
    else:
        issue = conn.execute(
            "INSERT INTO issues(service_id, name, state) VALUES (?, ?, 'historical')", (service, name),
        ).lastrowid
        _record(conn, service, "historical_task", [name], {"name": name}, issue=issue,
                reasons=["task_outside_catalog"])
    issues[service, name] = issue
    return issue


def _account(conn, name, telegram_id, table, previous, *, unverified_rejoin=False):
    """Only reuse a bound user by an active provider ID, never by a label."""
    if telegram_id is None:
        if (previous and previous["retired_at"] is None and previous["account_id"] is None
                and not unverified_rejoin):
            return previous["user_id"], None
        user = conn.execute(
            "INSERT INTO users(display_name, state) VALUES (?, 'review')", (name,),
        ).lastrowid
        return user, None
    external_id = str(telegram_id)
    owner = conn.execute(
        "SELECT user_id, account_id FROM user_accounts "
        "WHERE provider='telegram' AND external_id=? AND valid_to IS NULL", (external_id,),
    ).fetchone()
    if owner:
        return owner["user_id"], owner["account_id"]
    user = conn.execute("INSERT INTO users(display_name) VALUES (?)", (name,)).lastrowid
    # valid_from is the observation time, not an invented date of first association.
    account = conn.execute(
        "INSERT INTO user_accounts(user_id, provider, external_id, verification_source) "
        "VALUES (?, 'telegram', ?, ?)", (user, external_id, table),
    ).lastrowid
    return user, account


def _people(conn, issues, contact_rebind):
    # A recreated catalog task must not inherit contacts from its historical namesake.
    bound = {}
    if any(r[1] == "issue_id" for r in conn.execute("PRAGMA table_info(responsible_contacts)")):
        for sid, task, account, issue in conn.execute(
            "SELECT service_id,task,telegram_id,issue_id FROM responsible_contacts"
        ):
            if (sid, task, account) in bound:
                raise ValueError("Неоднозначная задача контакта.")
            bound[sid, task, account] = issue
    rows = conn.execute(
        "SELECT * FROM (SELECT service_id, name, telegram_id, NULL AS task, source, in_list, day_offset, "
        "month_min, month_max, updated_at FROM service_members "
        "UNION ALL SELECT service_id, name, telegram_id, task, 'contact', 0, NULL, NULL, NULL, "
        "updated_at FROM responsible_contacts) ORDER BY service_id, task, in_list DESC, "
        "source='excel', name, telegram_id"
    ).fetchall()
    names = defaultdict(set)
    labels = defaultdict(set)
    seen_members = set()
    seen_accounts = set()
    seen_sources = set()
    for row in rows:
        service, name, telegram_id = row["service_id"], row["name"], row["telegram_id"]
        names[service, name].add(telegram_id)
        if telegram_id is not None:
            labels[service, telegram_id].add(name)

    for row in rows:
        service, name, telegram_id = row["service_id"], row["name"], row["telegram_id"]
        task = row["task"]
        table, key = ("service_members", [name]) if task is None else ("responsible_contacts", [task, telegram_id])
        previous = _previous(conn, service, table, key)
        valid_id = type(telegram_id) is int and telegram_id > 0
        # Excel retains the row when a member leaves. A later unlinked
        # namesake is not evidence that the same person rejoined.
        state = "inactive" if row["source"] == "excel" and not row["in_list"] else "active"
        unverified_rejoin = False
        if not valid_id and previous and previous["account_id"] is None and state == "active":
            prior = json.loads(previous["source_json"])
            unverified_rejoin = prior["source"] == "excel" and not prior["in_list"]
        user, account = _account(conn, name, telegram_id if valid_id else None, table, previous,
                                 unverified_rejoin=unverified_rejoin)
        if account is not None:
            seen_accounts.add(account)
        reasons = set()
        if not valid_id:
            reasons.add("no_verified_account")
        if len(names[service, name]) > 1:
            reasons.add("ambiguous_local_name")
        if len(labels[service, telegram_id]) > 1:
            reasons.add("multiple_local_names")
        if unverified_rejoin:
            reasons.add("unverified_rejoin")
        elif previous and previous["user_id"] != user and (previous["account_id"] or account):
            reasons.add("account_changed")

        # A contact with no roster row is a participant in the legacy reader.
        # Process actual member rows first so a contact cannot reactivate a leaver.
        member = conn.execute(
            "SELECT * FROM memberships WHERE service_id=? AND user_id=? "
            "ORDER BY state='active' DESC, membership_id DESC LIMIT 1", (service, user),
        ).fetchone()
        if member:
            membership = member["membership_id"]
            if member["local_name"] != name:
                reasons.add("multiple_local_names")
            if membership not in seen_members and member["state"] != "review":
                fields = ("day_offset", "month_min", "month_max")
                local_name = name if len(labels[service, telegram_id]) == 1 else member["local_name"]
                if (member["state"] != state or member["local_name"] != local_name
                        or any(member[k] != row[k] for k in fields)):
                    conn.execute(
                        "UPDATE memberships SET local_name=?, state=?, day_offset=?, month_min=?, month_max=? "
                        "WHERE membership_id=?",
                        (local_name, state, row["day_offset"], row["month_min"], row["month_max"], membership),
                    )
        else:
            membership = conn.execute(
                "INSERT INTO memberships(service_id, user_id, local_name, day_offset, month_min, month_max, state) "
                "VALUES (?,?,?,?,?,?,?)", (service, user, name, row["day_offset"], row["month_min"],
                                         row["month_max"], state),
            ).lastrowid
        seen_members.add(membership)
        issue = bound.get((service, task, telegram_id))
        if issue is not None:
            origin = previous
            if contact_rebind and contact_rebind[1] == account:
                # The verified account change moves the contact in place. Its
                # old source key still contains the previous Telegram number.
                origin = _previous(conn, service, table, [task, contact_rebind[0]])
                if not origin or (origin["user_id"], origin["membership_id"]) != (user, membership):
                    raise ValueError("Не удалось проверить владельца контакта.")
            if not origin or origin["retired_at"] or origin["issue_id"] != issue:
                raise ValueError("Не удалось проверить прежнюю задачу контакта.")
        elif task is not None:
            issue = _issue_for(conn, issues, service, task)
        seen_sources.add(_record(conn, service, table, key, dict(row), user=user, account=account,
                                 membership=membership, issue=issue, reasons=sorted(reasons)))

    # This is a complete snapshot of both current binding tables. Do not
    # extend an observed binding across an unbind/rebind gap on a later pass.
    for row in conn.execute(
        "SELECT source_id FROM identity_sources WHERE membership_id IS NOT NULL AND retired_at IS NULL "
        "AND source_table IN ('service_members','responsible_contacts')"
    ).fetchall():
        if row["source_id"] not in seen_sources:
            conn.execute("UPDATE identity_sources SET retired_at=CURRENT_TIMESTAMP WHERE source_id=?",
                         (row["source_id"],))
    for row in conn.execute(
        "SELECT account_id FROM user_accounts WHERE provider='telegram' AND valid_to IS NULL "
        "AND verification_source IN ('service_members','responsible_contacts')"
    ).fetchall():
        if row["account_id"] not in seen_accounts:
            conn.execute("UPDATE user_accounts SET valid_to=CURRENT_TIMESTAMP WHERE account_id=?",
                         (row["account_id"],))
    for row in conn.execute(
        "SELECT membership_id FROM memberships WHERE state='active' AND membership_id IN "
        "(SELECT membership_id FROM identity_sources WHERE membership_id IS NOT NULL "
        "AND source_table IN ('service_members','responsible_contacts'))"
    ).fetchall():
        if row["membership_id"] not in seen_members:
            conn.execute("UPDATE memberships SET state='inactive' WHERE membership_id=?", (row["membership_id"],))


def _membership_issues(conn):
    """Project current crosswalks. Never resolve a person or historical issue by display name."""
    links = set()
    members = {}
    references = []
    for row in conn.execute(
        "SELECT service_id, source_key, membership_id, issue_id FROM identity_sources "
        "WHERE retired_at IS NULL AND source_table='service_members'"
    ):
        service, key, membership, issue = row
        parts = json.loads(key)
        if membership is not None:
            members[service, parts[0]] = membership
        elif issue is not None:
            references.append((service, parts, issue))
    origins = {"tasks_json": "roster", "week_tasks_json": "same_week"}
    for service, (name, field, _), issue in references:
        links.add((service, members[service, name], issue, origins[field]))
    links.update(tuple(row) for row in conn.execute(
        "SELECT service_id, membership_id, issue_id, 'contact' FROM identity_sources "
        "WHERE retired_at IS NULL AND source_table='responsible_contacts' AND issue_id IS NOT NULL"
    ))
    links.update(tuple(row) for row in conn.execute(
        "SELECT m.service_id, m.membership_id, i.issue_id, 'implicit' FROM memberships m "
        "JOIN issues i ON i.service_id=m.service_id AND i.implicit=1 AND i.state='active' "
        "WHERE m.state='active'"
    ))
    current = {tuple(row) for row in conn.execute(
        "SELECT service_id, membership_id, issue_id, origin FROM membership_issues"
    )}
    conn.executemany(
        "DELETE FROM membership_issues WHERE service_id=? AND membership_id=? AND issue_id=? AND origin=?",
        sorted(current - links),
    )
    conn.executemany(
        "INSERT INTO membership_issues(service_id, membership_id, issue_id, origin) VALUES (?,?,?,?)",
        sorted(links - current),
    )


def backfill_catalog(conn: sqlite3.Connection, *, contact_rebind: tuple[int, int] | None = None) -> dict[str, int]:
    """Populate an isolated catalog from a consistent legacy snapshot. No sends or legacy writes."""
    _check_transaction(conn)
    issues = _catalog_issues(conn)
    services = {row["id"] for row in conn.execute("SELECT id FROM services")}
    seen = set()
    for service, table, key, name in _task_references(conn, seen):
        # A later catalog entry of the same name must not take over a
        # historical task or an orphan from a formerly unknown service.
        prior = _previous(conn, service, table, key)
        if prior and prior["retired_at"] is None:
            seen.add(prior["source_id"])
        elif service not in services:
            seen.add(_record(conn, service, table, key, {"task": name}, reasons=["unknown_service"]))
        else:
            issue = _issue_for(conn, issues, service, name)
            seen.add(_record(conn, service, table, key, {"task": name}, issue=issue))
    # A repaired or removed snapshot is no longer current. Retain its
    # original crosswalk and review record, never repoint it on reappearance.
    managed = (*_DIRECT_TASK_SOURCES, *(table for table, _, _ in _TASK_SNAPSHOTS))
    for row in conn.execute(
        "SELECT source_id FROM identity_sources WHERE retired_at IS NULL AND membership_id IS NULL "
        f"AND source_table IN ({','.join('?' for _ in managed)})", managed,
    ).fetchall():
        if row["source_id"] not in seen:
            conn.execute("UPDATE identity_sources SET retired_at=CURRENT_TIMESTAMP WHERE source_id=?",
                         (row["source_id"],))
    _people(conn, issues, contact_rebind)
    _membership_issues(conn)
    return {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("users", "user_accounts", "memberships", "membership_issues", "issues", "identity_sources", "identity_review")
    }

"""Shadow projections of legacy delivery evidence and replacement history.

Only the existing registry and journal own send/retry/deletion decisions. In
particular, the independent Telegram spool is consumed by journal recovery,
never by this module. No message bodies or transport credentials are copied.
"""
from __future__ import annotations

import json
from collections import Counter

from .identity_catalog import _check_transaction, _digest, _json, legacy_task_keys
from .task_reuse import current_issue_sql


TABLES = {"replacements", "publications", "receipts", "delivery_markers"}

# Source primary key and allowlisted recovery metadata. Keep queue cursors
# (including partial MAX sends) distinct from successful delivery marks.
_MARKERS = {
    "telegram_pending_receipts": ("delivery_id", "chat_id,message_id,sent_at"),
    "max_pending_receipts": ("delivery_id", "chat_id,message_id,sent_at"),
    "group_reminder_deliveries": ("reminder_id,event_date,recipient_key", "delivered_at"),
    "service_reminder_deliveries": ("service_id,reminder_id,event_date,recipient_key", "delivered_at"),
    "user_reminder_deliveries": ("schedule_id,event_date", "delivered_at"),
    "month_summary_deliveries": ("telegram_id,month", "delivered_at"),
    "event_note_deliveries": ("event_sunday,service_id", "delivered_at"),
    "readiness_reminders": ("run_id,telegram_id", "sent_at"),
    "readiness_notices": ("service_id,month,kind", "sent_at"),
    "pending_schedule_cleanup": ("service_id,chat_id,message_id", "month,created_at,superseded"),
    "group_reminder_message_expirations": (
        "chat_id,message_id", "id,service_id,reminder_id,event_date,delete_at,attempts,next_attempt_at,failed_at",
    ),
    "group_reminder_expiry_captures": (
        "id", "service_id,reminder_id,event_date,message_refs_json,ttl_hours,sent_at",
    ),
    "max_group_reminder_parts": (
        "reminder_id,event_date,chat_id", "version,next_part,generation,run_date,last_day,layout_version",
    ),
    "max_messages": (
        "service_id,chat_id,event_key", "id,next_part,rejected,parts_json IS NOT NULL,"
        "replacement_json IS NOT NULL,schedule_approved_at",
    ),
    "max_schedule_failures": ("service_id,month,chat_id", "telegram_signature"),
}
_REPLACEMENTS = {"service_replacements", "service_replacement_history"}
_PUBLICATIONS = {"schedule_plans", "max_schedule_publications", "max_chat_schedule_history", "max_group_chats"}
SOURCE_TABLES = {*_MARKERS, *_REPLACEMENTS, *_PUBLICATIONS, "reminder_journal"}

_DDL = (
    """CREATE TABLE IF NOT EXISTS replacements (
        replacement_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_key TEXT NOT NULL, source_json TEXT NOT NULL,
        historical INTEGER NOT NULL CHECK(historical IN (0,1)),
        revision INTEGER, approval_revision INTEGER,
        service_id TEXT NOT NULL, issue_id INTEGER, version_id INTEGER, assignment_id INTEGER,
        old_user_id INTEGER NOT NULL REFERENCES users(user_id),
        new_user_id INTEGER NOT NULL REFERENCES users(user_id),
        event_date TEXT NOT NULL, source_sunday TEXT, source TEXT NOT NULL,
        created_at TEXT NOT NULL, actor_telegram_id INTEGER, review_reason TEXT,
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        retired_by TEXT REFERENCES identity_operations(operation_id),
        CHECK ((version_id IS NULL) = (assignment_id IS NULL)),
        CHECK (assignment_id IS NOT NULL OR review_reason IS NOT NULL),
        FOREIGN KEY(service_id, issue_id) REFERENCES issues(service_id, issue_id),
        FOREIGN KEY(service_id, version_id, assignment_id)
            REFERENCES assignments(service_id, version_id, assignment_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS replacements_current
       ON replacements(source_key) WHERE retired_by IS NULL""",
    """CREATE INDEX IF NOT EXISTS replacements_assignment
       ON replacements(service_id, version_id, assignment_id)""",
    """CREATE TABLE IF NOT EXISTS publications (
        publication_id INTEGER PRIMARY KEY AUTOINCREMENT,
        service_id TEXT NOT NULL, month TEXT NOT NULL,
        channel TEXT NOT NULL CHECK(channel IN ('telegram','max')),
        version_id INTEGER, chat_id INTEGER, signature TEXT,
        source_key TEXT NOT NULL, references_json TEXT NOT NULL,
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        retired_by TEXT REFERENCES identity_operations(operation_id),
        FOREIGN KEY(service_id, version_id) REFERENCES plan_versions(service_id, version_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS publications_current
       ON publications(source_key) WHERE retired_by IS NULL""",
    """CREATE TABLE IF NOT EXISTS receipts (
        delivery_id INTEGER PRIMARY KEY, service_id TEXT NOT NULL,
        reminder_id INTEGER NOT NULL, event_date TEXT, channel TEXT NOT NULL,
        source TEXT NOT NULL, ttl_hours INTEGER, status TEXT NOT NULL, chat_id INTEGER, message_id TEXT,
        queued_at TEXT, sent_at TEXT, delete_at TEXT, next_attempt_at TEXT, attempts INTEGER NOT NULL,
        finished_at TEXT, reason TEXT, delivery_key TEXT UNIQUE, dispatch_key TEXT, planned_at TEXT,
        receipt_pending INTEGER NOT NULL, body_until TEXT, version_id INTEGER,
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        UNIQUE(channel,chat_id,message_id),
        FOREIGN KEY(service_id, version_id) REFERENCES plan_versions(service_id, version_id)
    )""",
    """CREATE TABLE IF NOT EXISTS delivery_markers (
        source_table TEXT NOT NULL, source_key TEXT NOT NULL, metadata_json TEXT NOT NULL,
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        PRIMARY KEY(source_table, source_key)
    ) WITHOUT ROWID""",
)


def create_schema(db):
    _check_transaction(db)
    for statement in _DDL:
        db.execute(statement)
    for table, mutable in (
        ("publications", {"retired_by"}),
        ("replacements", {"historical", "revision", "approval_revision", "retired_by"}),
    ):
        protected = ",".join(r[1] for r in db.execute(f"PRAGMA table_info({table})") if r[1] not in mutable)
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE OF {protected} ON {table} "
                   "BEGIN SELECT RAISE(ABORT, 'Immutable history'); END")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} "
                   "BEGIN SELECT RAISE(ABORT, 'Immutable history'); END")


def _replacement_rows(db):
    # The archive has no key. A repeated identical event is still a separate
    # occurrence. On overwrite the old current row simply moves to the archive.
    fields = ("service_id,event_date,task,old_name,new_name,telegram_id,username,"
              "source,created_by,created_at,source_sunday")
    occurrences = Counter()
    for historical, table in ((1, "service_replacement_history"), (0, "service_replacements")):
        extra = "" if historical else ",revision,approval_revision"
        order = "rowid" if historical else "revision,created_at,rowid"
        for row in db.execute(f"SELECT {fields}{extra} FROM {table} ORDER BY {order}"):
            item = dict(row)
            revision = item.pop("revision", None)
            approval = item.pop("approval_revision", None)
            raw = _json(item)
            digest = _digest(raw)
            occurrences[digest] += 1
            key = f"{digest}:{occurrences[digest]}"
            yield key, (raw, historical, revision, approval)


def _original(db, item, revision):
    """Match a unique *slot* in the recorded week, never a roster name.

    The next link in A → B → C still refers to A's assignment. A later
    approval cannot be used to reconstruct an older replacement.
    """
    candidates = db.execute("""
        SELECT a.assignment_id, a.version_id, a.issue_id, a.user_id, a.resolution, -1 AS revision
        FROM assignments a JOIN plan_heads h USING(version_id)
        JOIN plan_versions v USING(version_id)
        WHERE h.kind='approved' AND a.service_id=:service_id AND a.task_name=:task
          AND :event_date BETWEEN a.starts_on AND a.ends_on
          AND (:source_sunday IS NULL OR a.sunday=:source_sunday)
          AND a.user_id IS NOT NULL AND (a.person_key=:old_name OR a.label=:old_name)
          AND julianday(json_extract(v.source_json,'$.approved_at'))<=julianday(:created_at)
        UNION ALL
        SELECT r.assignment_id, r.version_id, r.issue_id, r.new_user_id,
               CASE WHEN r.review_reason IS NOT NULL THEN 'review' ELSE 'verified' END, r.revision
        FROM replacements r JOIN plan_heads h USING(version_id)
        WHERE h.kind='approved' AND r.service_id=:service_id AND r.event_date=:event_date
          AND r.retired_by IS NULL AND r.historical=0
          AND json_extract(r.source_json,'$.task')=:task
          AND json_extract(r.source_json,'$.new_name')=:old_name
          AND r.source_sunday IS :source_sunday AND r.approval_revision<=r.revision
          AND (r.revision<:revision OR
               (r.revision=0 AND :revision=0 AND julianday(r.created_at)<julianday(:created_at)))
        ORDER BY revision
    """, {**item, "revision": revision}).fetchall()
    # A → B → A still has one original assignment. Prefer the actual
    # substitute when both the latest chain link and the slot match.
    if len({r["assignment_id"] for r in candidates}) == 1:
        return candidates[-1]
    return None


def _add_replacement(db, operation, key, values, *, baseline, aggregate):
    from .identity_plans import account_owner

    raw, historical, revision, approval = values
    item = json.loads(raw)
    service = item["service_id"]
    slot = None if approval and approval > revision else _original(db, item, revision)
    owner = account_owner(db, service, item["telegram_id"], item["created_at"]) if item["telegram_id"] else None
    reasons = []
    if not slot:
        reasons.append("unknown_assignment")
    elif slot["resolution"] == "review":
        reasons.append("unverified_assignment")
    if not owner:
        reasons.append("unverified_substitute")

    def isolated_user(name):
        return db.execute("INSERT INTO users(display_name, state) VALUES (?, 'review')", (name,)).lastrowid

    source_key = [item["task"]] if aggregate else [item["event_date"], item["task"]]
    reference = db.execute(
        "SELECT issue_id FROM identity_sources WHERE service_id=? AND source_table=? "
        "AND source_key=? AND retired_at IS NULL",
        (service, "service_replacement_history" if historical else "service_replacements", _json(source_key)),
    ).fetchone()
    issue = reference and reference[0]
    if not (historical or aggregate or baseline):
        # A retained day may still belong to a deleted task. Reject the entire
        # write, including a poll claim, instead of changing an old chain's owner.
        current = db.execute(f"SELECT {current_issue_sql(':service_id', ':task')}", item).fetchone()[0]
        if issue is None or issue != current or (slot and slot["issue_id"] != issue):
            from .service_registry import StaleReplacementRequest

            raise StaleReplacementRequest("Задача замены изменилась. Проверьте график заново.")
    db.execute("""
        INSERT INTO replacements(source_key,source_json,historical,revision,approval_revision,
            service_id,issue_id,version_id,assignment_id,old_user_id,new_user_id,event_date,source_sunday,
            source,created_at,actor_telegram_id,review_reason,operation_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (key, raw, historical, revision, approval, service,
          slot["issue_id"] if slot else issue, slot and slot["version_id"],
          slot and slot["assignment_id"], slot["user_id"] if slot else isolated_user(item["old_name"]),
          owner[0] if owner else isolated_user(item["new_name"]), item["event_date"], item["source_sunday"],
          item["source"], item["created_at"], item["created_by"], ",".join(reasons) or None, operation))


def _publications(db):
    heads = {(service, month, kind): version for service, month, kind, version in db.execute(
        "SELECT service_id,month,kind,version_id FROM plans JOIN plan_heads USING(plan_id) "
        "WHERE kind IN ('telegram','max')"
    )}
    for row in db.execute("""
        SELECT service_id,month,chat_id,message_id,message_ids_json,thread_id,target_thread_id,
               publication_format,additional_publication_json,telegram_publication_signature,telegram_approved_at
        FROM schedule_plans WHERE message_id IS NOT NULL OR message_ids_json NOT IN ('[]','')
            OR additional_publication_json IS NOT NULL
    """):
        refs = dict(row)
        service, month = refs.pop("service_id"), refs.pop("month")
        signature = refs.pop("telegram_publication_signature")
        yield _json(["telegram", service, month]), (
            service, month, "telegram", heads.get((service, month, "telegram")), refs["chat_id"], signature, _json(refs),
        )
    for row in db.execute("""
        SELECT service_id,month,chat_id,signature,assignments_json,0 FROM max_schedule_publications
        LEFT JOIN max_group_chats USING(service_id)
        UNION ALL
        SELECT service_id,month,chat_id,signature,assignments_json,1 FROM max_chat_schedule_history
    """):
        service, month, chat, signature, assignments, history = row
        version = heads.get((service, month, "max"))
        if history:
            matches = db.execute("""
                SELECT version_id FROM plan_versions JOIN plans USING(plan_id,service_id)
                WHERE service_id=? AND month=? AND kind='max' AND json_extract(source_json,'$.signature')=?
                  AND json_extract(source_json,'$.assignments_json')=?
            """, (service, month, signature, assignments)).fetchall()
            version = matches[0][0] if len(matches) == 1 else None
        yield _json(["max", service, month, history, chat]), (
            service, month, "max", version, chat, signature, _json({"assignments_json": assignments}),
        )


_RECEIPT_FIELDS = (
    "service_id,reminder_id,event_date,channel,source,ttl_hours,status,chat_id,message_id,queued_at,sent_at,"
    "delete_at,next_attempt_at,attempts,finished_at,reason,delivery_key,dispatch_key,planned_at,receipt_pending,body_until"
)
_PUBLICATION_FIELDS = "service_id,month,channel,version_id,chat_id,signature,references_json"


def _changes(db, source, table, fields, key, where=""):
    """Yield only differences, preserving multiplicity through source keys."""
    saved = {row[0]: tuple(row)[1:] for row in db.execute(f"SELECT {key},{fields} FROM {table} {where}")}
    for identity, values in source:
        previous = saved.pop(identity, None)
        if previous != values:
            yield identity, previous, values
    for identity, previous in saved.items():
        yield identity, previous, None


def _replacements_delta(db):
    return _changes(db, _replacement_rows(db), "replacements",
                    "source_json,historical,CASE WHEN NOT historical THEN revision END,"
                    "CASE WHEN NOT historical THEN approval_revision END", "source_key", "WHERE retired_by IS NULL")


def _publications_delta(db):
    return _changes(db, _publications(db), "publications", _PUBLICATION_FIELDS,
                    "source_key", "WHERE retired_by IS NULL")


def _receipts_delta(db):
    # Keep the full journal inside SQLite. Return only dirty rows, comparing
    # NULLs explicitly. Journal IDs can be reused after a legacy repair.
    columns = _RECEIPT_FIELDS.split(",")
    current = ",".join("j." + c for c in columns)
    saved = ",".join("r." + c for c in columns)
    for row in db.execute(f"""
        SELECT j.id,r.delivery_id,r.version_id,
               (j.service_id,j.reminder_id,j.event_date,j.channel,j.queued_at,j.delivery_key)
               IS (r.service_id,r.reminder_id,r.event_date,r.channel,r.queued_at,r.delivery_key),
               {current}
        FROM reminder_journal j LEFT JOIN receipts r ON j.id=r.delivery_id
        WHERE ({current}) IS NOT ({saved})
    """):
        yield row[0], row[1], tuple(row)[4:], row[2], row[3]
    for key, in db.execute("SELECT delivery_id FROM receipts r WHERE NOT EXISTS "
                           "(SELECT 1 FROM reminder_journal j WHERE j.id=r.delivery_id)"):
        yield key, key, None, None, False


def _markers_delta(db, table):
    key, data = _MARKERS[table]
    source = ((k, (v,)) for k, v in db.execute(f"SELECT json_array({key}),json_array({data}) FROM {table}"))
    return _changes(db, source, "delivery_markers", "metadata_json", "source_key", f"WHERE source_table='{table}'")


def _receipt_version(db, service, event_date, queued_at):
    # Group reminders can cover several Sundays. Do not select a plan by
    # calendar month or invent a link when a date has more than one owner.
    versions = db.execute("""
        SELECT DISTINCT a.version_id FROM assignments a JOIN plan_heads h USING(version_id)
        JOIN plan_versions v USING(version_id)
        WHERE a.service_id=? AND h.kind='approved' AND (a.sunday=? OR ? BETWEEN a.starts_on AND a.ends_on)
          AND julianday(json_extract(v.source_json,'$.approved_at'))<=julianday(?)
    """, (service, event_date, event_date, queued_at)).fetchall()
    return versions[0][0] if len(versions) == 1 else None


def _sync_replacements(db, operation_id, *, baseline):
    aggregate = legacy_task_keys(db)
    for key, previous, values in _replacements_delta(db):
        if not values:
            db.execute("UPDATE replacements SET retired_by=? WHERE source_key=? AND retired_by IS NULL",
                       (operation_id, key))
        elif previous:
            db.execute("UPDATE replacements SET historical=?,revision=coalesce(?,revision),"
                       "approval_revision=coalesce(?,approval_revision) "
                       "WHERE source_key=? AND retired_by IS NULL", (*values[1:], key))
        else:
            _add_replacement(db, operation_id, key, values, baseline=baseline, aggregate=aggregate)


def _sync_publications(db, operation_id):
    for key, previous, values in _publications_delta(db):
        if previous:
            db.execute("UPDATE publications SET retired_by=? WHERE source_key=? AND retired_by IS NULL",
                       (operation_id, key))
        if values:
            db.execute(f"INSERT INTO publications(source_key,{_PUBLICATION_FIELDS},operation_id) "
                       "VALUES (?,?,?,?,?,?,?,?,?)", (key, *values, operation_id))


def _sync_receipts(db, operation_id):
    # A legacy recovery may move a delivery key from a discarded row to
    # another one. Release all changed keys before inserting their new owners.
    changes = list(_receipts_delta(db))
    db.executemany("DELETE FROM receipts WHERE delivery_id=?", [(key,) for key, old, *_ in changes if old is not None])
    for key, _, values, version, same_delivery in changes:
        if values:
            if not same_delivery:
                row = dict(zip(_RECEIPT_FIELDS.split(","), values))
                version = _receipt_version(db, row["service_id"], row["event_date"], row["queued_at"])
            placeholders = ",".join("?" for _ in values)
            db.execute(f"INSERT INTO receipts(delivery_id,{_RECEIPT_FIELDS},version_id,operation_id) "
                       f"VALUES (?,{placeholders},?,?)", (key, *values, version, operation_id))


def sync(db, operation_id, baseline=False):
    """Run after plans in the same transaction. A retry performs no DML."""
    _check_transaction(db)
    dirty = set() if baseline else {row[0] for row in db.execute("SELECT source FROM identity_pending")}
    dirty = dirty or SOURCE_TABLES
    if dirty & _REPLACEMENTS:
        _sync_replacements(db, operation_id, baseline=baseline)
    if dirty & _PUBLICATIONS:
        _sync_publications(db, operation_id)
    if "reminder_journal" in dirty:
        _sync_receipts(db, operation_id)
    for table in sorted(dirty.intersection(_MARKERS)):
        for key, previous, values in _markers_delta(db, table):
            if values:
                db.execute("INSERT OR REPLACE INTO delivery_markers VALUES (?,?,?,?)",
                           (table, key, values[0], operation_id))
            else:
                db.execute("DELETE FROM delivery_markers WHERE source_table=? AND source_key=?", (table, key))


def discrepancies(db):
    """Compare both directions without returning keys, chat IDs, names or text."""
    result = []
    for table, delta in (
        ("replacements", _replacements_delta(db)),
        ("publications", _publications_delta(db)),
        ("receipts", _receipts_delta(db)),
        *((table, _markers_delta(db, table)) for table in _MARKERS),
    ):
        count = sum(1 for _ in delta)
        if count:
            result.append({"table": table, "different": count})
    return result

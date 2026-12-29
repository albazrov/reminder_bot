"""Upgrade mutable delivery inputs without changing receipts or the append-only audit."""
from .identity_catalog import _previous, _json

_KEYS = {
    "responsible_contacts": ("service_id", "task", "telegram_id"),
    "service_confirmations": ("service_id", "event_date", "task", "telegram_id"),
    "service_replacements": ("service_id", "event_date", "task", "old_name"),
    "username_bindings": ("service_id", "name", "task"),
    "user_reminder_texts": ("actor_id", "service_id", "task"),
}
TABLES = frozenset(_KEYS)
_CHILDREN = ("user_reminder_schedules", "user_reminder_deliveries")
_DEFINITIONS = {
    "responsible_contacts": """
        contact_id INTEGER PRIMARY KEY,
        task TEXT NOT NULL, name TEXT NOT NULL, telegram_id INTEGER NOT NULL CHECK(telegram_id>0),
        username TEXT NOT NULL DEFAULT '', updated_by INTEGER NOT NULL CHECK(updated_by>0),
        updated_at TEXT NOT NULL, UNIQUE(service_id,issue_id,telegram_id)""",
    "service_confirmations": """
        confirmation_id INTEGER PRIMARY KEY,
        event_date TEXT NOT NULL, task TEXT NOT NULL, telegram_id INTEGER NOT NULL CHECK(telegram_id>0),
        name TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('confirmed','declined')),
        updated_at TEXT NOT NULL, UNIQUE(service_id,event_date,issue_id,telegram_id)""",
    "service_replacements": """
        change_id INTEGER PRIMARY KEY, event_date TEXT NOT NULL, task TEXT NOT NULL,
        old_name TEXT NOT NULL, new_name TEXT NOT NULL,
        telegram_id INTEGER CHECK(telegram_id IS NULL OR telegram_id>0),
        username TEXT NOT NULL DEFAULT '', source TEXT NOT NULL CHECK(source IN ('poll','admin')),
        created_by INTEGER, created_at TEXT NOT NULL, source_sunday TEXT,
        revision INTEGER NOT NULL DEFAULT 0, approval_revision INTEGER NOT NULL DEFAULT 0,
        replacement_id INTEGER UNIQUE REFERENCES replacements(replacement_id)""",
    "username_bindings": """
        request_id INTEGER PRIMARY KEY, membership_id INTEGER,
        needs_review INTEGER NOT NULL DEFAULT 0 CHECK(needs_review IN (0,1)), name TEXT NOT NULL, task TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL, tasks_json TEXT NOT NULL DEFAULT '[]',
        actor_id INTEGER NOT NULL CHECK(actor_id>0), created_at TEXT NOT NULL,
        FOREIGN KEY(service_id,membership_id) REFERENCES memberships(service_id,membership_id)""",
    "user_reminder_texts": """
        id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL CHECK(actor_id>0),
        task TEXT NOT NULL, body TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(actor_id,service_id,issue_id)""",
}


def binding_owner(db, sid, name):
    """None means no current participant. A homonym requires manual resolution."""
    matches = db.execute(
        "SELECT DISTINCT membership_id FROM identity_sources WHERE service_id=? AND retired_at IS NULL "
        "AND source_table IN ('service_members','responsible_contacts') AND membership_id IS NOT NULL "
        "AND json_extract(source_json,'$.name')=? LIMIT 2", (sid, name),
    ).fetchall()
    if len(matches) > 1:
        raise ValueError("Уточните участника перед привязкой Telegram.")
    return matches[0][0] if matches else None


def require_owner(db, sid, name, expected):
    if expected is not ... and binding_owner(db, sid, name) != expected:
        raise ValueError("Состав изменился. Повторите привязку Telegram.")


def existing(db, table, *key):
    """Resolve the legacy command once under a writer lock. Never pick an arbitrary match."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    predicate = " AND ".join(f"{col}=?" for col in _KEYS[table])
    rows = db.execute(f"SELECT rowid FROM {table} WHERE {predicate} LIMIT 2", key).fetchall()
    if len(rows) > 1:
        raise ValueError("Несколько записей соответствуют назначению. Уточните участника и задачу.")
    return rows[0][0] if rows else None


def _replacement_links(db):
    from .identity_delivery import _replacement_rows

    links = {}
    for key, (raw, historical, revision, _) in _replacement_rows(db):
        if not historical:
            link = db.execute("SELECT replacement_id,issue_id FROM replacements WHERE source_key=? "
                              "AND source_json=? AND historical=0 AND retired_by IS NULL", (key, raw)).fetchall()
            if len(link) != 1 or (raw, revision) in links:
                raise ValueError("Не удалось однозначно определить запись истории замены.")
            links[raw, revision] = tuple(link[0])
    return links


def refresh(db, changed=TABLES):
    """Resolve source IDs in the same transaction, after all projection writers."""
    for table in sorted(changed & TABLES):
        if not any(r[1] == "issue_id" for r in db.execute(f"PRAGMA table_info({table})")):
            continue
        links = _replacement_links(db) if table == "service_replacements" else {}
        for row in db.execute(f"SELECT rowid AS locator,* FROM {table}").fetchall():
            sid, task = row["service_id"], row["task"]
            if table == "service_replacements":
                raw = _json({k: row[k] for k in (
                    "service_id", "event_date", "task", "old_name", "new_name", "telegram_id",
                    "username", "source", "created_by", "created_at", "source_sunday",
                )})
                replacement, issue = links[raw, row["revision"]]
                if (row["replacement_id"], row["issue_id"]) != (replacement, issue):
                    db.execute("UPDATE service_replacements SET replacement_id=?,issue_id=? WHERE change_id=?",
                               (replacement, issue, row["locator"]))
                continue
            if table == "username_bindings":
                if not task or row["issue_id"] is not None:
                    continue
                current = db.execute("SELECT issue_id FROM service_tasks WHERE service_id=? AND name=?",
                                     (sid, task)).fetchall()
                if len(current) == 1 and current[0][0] and not row["needs_review"]:
                    db.execute("UPDATE username_bindings SET issue_id=? WHERE request_id=?",
                               (current[0][0], row["locator"]))
                    continue
            key = [task, row["telegram_id"]] if table == "responsible_contacts" else [task]
            source = _previous(db, sid, table, key)
            if not source or source["retired_at"] or source["issue_id"] is None:
                raise ValueError("Не удалось проверить задачу записи доставки.")
            if row["issue_id"] is None:
                db.execute(f"UPDATE {table} SET issue_id=? WHERE rowid=?", (source["issue_id"], row["locator"]))
            elif row["issue_id"] != source["issue_id"]:
                raise ValueError("Смена владельца задачи требует проверки.")


def prepare(db):
    if not db.in_transaction or not db.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise RuntimeError("Требуется транзакция с проверкой внешних ключей.")
    installed = {t for t in TABLES if any(r[1] == "issue_id" for r in db.execute(f"PRAGMA table_info({t})"))}
    if installed:
        if installed != TABLES:
            raise ValueError("Частичная миграция ключей доставки.")
        refresh(db)
        return
    tables = (*_KEYS, *_CHILDREN)
    for child, parent in db.execute(
        "SELECT s.name, f.[table] FROM sqlite_schema s JOIN pragma_foreign_key_list(s.name) f "
        "WHERE s.type='table'"
    ):
        if parent.lower() in tables and (child, parent) not in {
            ("user_reminder_schedules", "user_reminder_texts"),
            ("user_reminder_deliveries", "user_reminder_schedules"),
        }:
            raise ValueError("Неизвестная ссылка на таблицу доставки.")
    # Older binaries otherwise commit a destructive rebuild before checking the projection.
    db.execute("CREATE VIEW responsible_contacts_v2 AS SELECT 1 AS incompatible WHERE 0")
    objects = []
    sequences = dict(db.execute("SELECT name,seq FROM sqlite_sequence WHERE name IN "
                                "('user_reminder_texts','user_reminder_schedules')"))
    children = {}
    fields = {}
    for table in tables:
        objects.extend(r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE tbl_name=? "
                                              "AND type IN ('trigger','index') AND sql IS NOT NULL", (table,)))
        if table in _CHILDREN:
            children[table] = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
        fields[table] = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
        if not all(name.isidentifier() for name in fields[table]):
            raise ValueError("Неизвестная структура таблицы доставки.")
        db.execute(f"CREATE TEMP TABLE saved_{table} AS SELECT rowid AS locator,* FROM {table}")
    for table in reversed(tables):
        db.execute(f"DROP TABLE {table}")
    for table in tables:
        if table in children:
            db.execute(children[table])
        else:
            db.execute(f"""CREATE TABLE {table} (
                service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
                issue_id INTEGER, {_DEFINITIONS[table]},
                FOREIGN KEY(service_id,issue_id) REFERENCES issues(service_id,issue_id)
                    DEFERRABLE INITIALLY DEFERRED)""")
            db.execute(f"CREATE INDEX lookup_{table} ON {table}({','.join(_KEYS[table])})")
        columns = ",".join(fields[table])
        if "id" in fields[table]:
            db.execute(f"INSERT INTO {table}({columns}) SELECT {columns} FROM saved_{table}")
        else:
            db.execute(f"INSERT INTO {table}(rowid,{columns}) SELECT locator,{columns} FROM saved_{table}")
        db.execute(f"DROP TABLE temp.saved_{table}")
    for table in ("user_reminder_texts", "user_reminder_schedules"):
        db.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
        if table in sequences:
            db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)", (table, sequences[table]))
    # Legacy requests have no proof of who owned the name at the time of creation.
    db.execute("UPDATE username_bindings SET needs_review=1")
    refresh(db)
    for sql in objects:
        db.execute(sql)

"""Move task configuration and its dependency to service-scoped catalog IDs."""
from .identity_catalog import _previous
from .task_reuse import reject_active_reuse


def migrated(db):
    return any(row[1] == "issue_id" for row in db.execute("PRAGMA table_info(service_tasks)"))


def refresh(db):
    """Resolve newly inserted rows only after catalog sync, before the guarded commit."""
    if not migrated(db):
        return
    for sid, name, current in db.execute("SELECT service_id,name,issue_id FROM service_tasks").fetchall():
        source = _previous(db, sid, "service_tasks", [name])
        if not source or source["retired_at"] or source["issue_id"] is None:
            raise ValueError("Нет подтверждённого идентификатора задачи.")
        issue = source["issue_id"]
        if current is None:
            db.execute("UPDATE service_tasks SET issue_id=? WHERE service_id=? AND name=? AND issue_id IS NULL",
                       (issue, sid, name))
        elif current != issue:
            raise ValueError("Изменился идентификатор существующей задачи.")
    reject_active_reuse(db)


def prepare(db):
    if not db.in_transaction or not db.execute("PRAGMA foreign_keys").fetchone()[0]:
        raise RuntimeError("Для переноса задач требуется транзакция с проверкой внешних ключей.")
    if migrated(db):
        refresh(db)
        if db.execute("SELECT 1 FROM service_task_dependencies d LEFT JOIN service_tasks t "
                      "USING(service_id,issue_id) WHERE t.name IS NOT d.task LIMIT 1").fetchone():
            raise ValueError("Связь указывает на другую задачу.")
        return
    tables = ("service_tasks", "service_task_dependencies")
    for child, parent in db.execute(
        "SELECT s.name, f.[table] FROM sqlite_schema s JOIN pragma_foreign_key_list(s.name) f "
        "WHERE s.type='table'"
    ):
        if parent.lower() in tables and (child, parent) != ("service_task_dependencies", "service_tasks"):
            raise ValueError("Неизвестная ссылка на таблицу задач.")
    objects = db.execute("SELECT sql FROM sqlite_schema WHERE tbl_name IN (?,?) "
                         "AND type IN ('trigger','index') AND sql IS NOT NULL", tables).fetchall()
    for table in reversed(tables):
        db.execute(f"CREATE TEMP TABLE saved_{table} AS SELECT rowid AS source_row,* FROM {table}")
        db.execute(f"DROP TABLE {table}")
    db.execute("""CREATE TABLE service_tasks (
        service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
        name TEXT NOT NULL, position INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
        aliases_json TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL CHECK(source IN ('catalog','admin')),
        people_needed INTEGER NOT NULL DEFAULT 1 CHECK(people_needed BETWEEN 1 AND 5),
        people_max INTEGER, day_offset INTEGER,
        same_week INTEGER NOT NULL DEFAULT 0 CHECK(same_week IN (0,1)),
        difficulty INTEGER NOT NULL DEFAULT 1 CHECK(difficulty BETWEEN 1 AND 3),
        show_schedule_label INTEGER NOT NULL DEFAULT 0 CHECK(show_schedule_label IN (0,1)),
        issue_id INTEGER,
        -- A new catalog entry has no ID until the end of the registry transaction.
        pending_issue INTEGER GENERATED ALWAYS AS (CASE WHEN issue_id IS NULL THEN 1 END) VIRTUAL
            REFERENCES identity_write_guard(id) DEFERRABLE INITIALLY DEFERRED,
        PRIMARY KEY(service_id,issue_id),
        FOREIGN KEY(service_id,issue_id) REFERENCES issues(service_id,issue_id)
    )""")
    cols = {r[1] for r in db.execute("PRAGMA table_info(service_tasks)")} - {"issue_id"}
    if cols != {r[1] for r in db.execute("PRAGMA table_info(saved_service_tasks)")} - {"source_row"} or {
        r[1] for r in db.execute("PRAGMA table_info(saved_service_task_dependencies)")
    } - {"source_row"} != {"service_id", "task", "anchors_json", "dependency_mode"}:
        raise ValueError("Неизвестная структура задач.")
    fields = ",".join(sorted(cols))
    db.execute(f"INSERT INTO service_tasks(rowid,{fields}) SELECT source_row,{fields} FROM saved_service_tasks")
    db.execute("""CREATE TABLE service_task_dependencies (
        service_id TEXT NOT NULL, task TEXT NOT NULL, anchors_json TEXT NOT NULL,
        dependency_mode TEXT CHECK(dependency_mode IN ('preferred','required')),
        issue_id INTEGER NOT NULL, PRIMARY KEY(service_id,issue_id),
        FOREIGN KEY(service_id,issue_id) REFERENCES service_tasks(service_id,issue_id) ON DELETE CASCADE
    )""")
    for sid, name in db.execute("SELECT service_id,name FROM service_tasks").fetchall():
        source = _previous(db, sid, "service_tasks", [name])
        if not source or source["retired_at"] or source["issue_id"] is None:
            raise ValueError("Не удалось сопоставить задачу.")
        db.execute("UPDATE service_tasks SET issue_id=? WHERE service_id=? AND name=?",
                   (source["issue_id"], sid, name))
    db.execute("""INSERT INTO service_task_dependencies(rowid,service_id,task,anchors_json,dependency_mode,issue_id)
                  SELECT d.source_row,d.service_id,d.task,d.anchors_json,d.dependency_mode,t.issue_id
                  FROM saved_service_task_dependencies d LEFT JOIN service_tasks t
                  ON t.service_id=d.service_id AND t.name=d.task""")
    for table in tables:
        db.execute(f"DROP TABLE temp.saved_{table}")
    db.execute("CREATE INDEX task_label_lookup ON service_tasks(service_id,name)")
    for sql, in objects:
        db.execute(sql)

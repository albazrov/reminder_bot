"""One stable issue per task-specific group reminder, no row for whole-service rules."""
from .identity_catalog import _previous


def installed(db):
    return db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='group_reminder_issues'"
    ).fetchone() is not None


def create(db):
    db.execute("""CREATE TABLE group_reminder_issues (
        reminder_id INTEGER PRIMARY KEY REFERENCES group_reminders(id) ON DELETE CASCADE,
        service_id TEXT NOT NULL, issue_id INTEGER NOT NULL,
        FOREIGN KEY(service_id,issue_id) REFERENCES issues(service_id,issue_id)
    )""")
    db.execute("CREATE INDEX reminder_issue_lookup ON group_reminder_issues(service_id,issue_id)")
    for verb in ("INSERT", "UPDATE"):
        db.execute(f"""CREATE TRIGGER reminder_issue_scope_{verb} BEFORE {verb} ON group_reminder_issues
            WHEN NOT EXISTS (SELECT 1 FROM group_reminders WHERE id=NEW.reminder_id
                             AND service_id=NEW.service_id AND task IS NOT NULL AND task!='')
            BEGIN SELECT RAISE(ABORT,'Mismatched reminder service'); END""")


def reconcile(db, *, writing):
    """Use the verified source generation, never a current issue found by display name."""
    old = {rid: (sid, issue) for rid, sid, issue in db.execute(
        "SELECT reminder_id,service_id,issue_id FROM group_reminder_issues"
    )}
    expected = {}
    for rid, sid, task in db.execute("SELECT id,service_id,task FROM group_reminders WHERE task!=''"):
        source = _previous(db, sid, "group_reminders", [task])
        if not source or source["retired_at"] or source["issue_id"] is None:
            raise ValueError("Не удалось подтвердить задачу группового напоминания.")
        expected[rid] = sid, source["issue_id"]
    if not writing and old != expected:
        raise ValueError("Нарушена связь напоминания с задачей.")
    for rid in old.keys() - expected.keys():
        db.execute("DELETE FROM group_reminder_issues WHERE reminder_id=?", (rid,))
    for rid, pair in expected.items():
        if old.get(rid) != pair:
            db.execute("INSERT INTO group_reminder_issues VALUES (?,?,?) ON CONFLICT(reminder_id) "
                       "DO UPDATE SET service_id=excluded.service_id,issue_id=excluded.issue_id", (rid, *pair))


def source(db):
    if not installed(db):
        return "group_reminders g LEFT JOIN service_tasks t ON t.service_id=g.service_id AND t.name=g.task"
    return ("group_reminders g LEFT JOIN group_reminder_issues gi "
            "ON gi.reminder_id=g.id AND gi.service_id=g.service_id "
            "LEFT JOIN service_tasks t ON t.service_id=gi.service_id AND t.issue_id=gi.issue_id")

"""ID-based registry reads. Legacy inputs remain writable during staged imports."""
from collections import defaultdict
import json

from . import member_key_migration


def ready(db):
    # The catalog is reconciled at commit. A writer may have just created
    # a task or a membership without a final ID yet.
    if getattr(db, "projected", None) is False:
        return False
    return member_key_migration.installed(db) and not db.execute(
        "SELECT 1 FROM identity_pending WHERE source IN ('service_tasks','service_members',"
        "'responsible_contacts','service_task_dependencies','service_display_names') LIMIT 1"
    ).fetchone()


def roster_tasks(db, sid):
    by_member = defaultdict(set)
    for mid, label in db.execute(
        "SELECT l.membership_id,t.name FROM membership_issues l JOIN service_tasks t "
        "USING(service_id,issue_id) WHERE l.service_id=? AND t.enabled=1 AND l.origin='roster'",
        (sid,),
    ):
        by_member[mid].add(label)
    return by_member


def dependencies(db, sid, relational):
    result = {}
    if relational:
        for issue, mode, label in db.execute(
            "SELECT d.issue_id,d.dependency_mode,t.name FROM issue_dependencies d "
            "JOIN service_tasks t ON t.service_id=d.service_id AND t.issue_id=d.anchor_issue_id "
            "WHERE d.service_id=? ORDER BY d.issue_id,d.position", (sid,),
        ):
            entry = result.setdefault(issue, {"requires_any": []})
            entry["requires_any"].append(label)
            if mode is not None:
                entry["dependency_mode"] = mode
    # Check the compatibility snapshot as well. An unresolved legacy rule
    # must never silently become a task with no restrictions.
    column = "issue_id" if relational else "task"
    raw = {}
    for key, anchors, mode in db.execute(
        f"SELECT {column},anchors_json,dependency_mode FROM service_task_dependencies WHERE service_id=?", (sid,),
    ):
        raw[key] = {"requires_any": json.loads(anchors)}
        if mode is not None:
            raw[key]["dependency_mode"] = mode
    if relational and result != raw:
        raise ValueError("Не удалось подтвердить связь задач. Проверьте её в настройках служения.")
    return result if relational else raw


def task_key(db, sid, label, expected=None):
    """Resolve legacy labels once under the same lock as the update."""
    from .task_key_migration import migrated

    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if not migrated(db):
        if expected is not None:
            raise ValueError("Справочник задач ещё не готов.")
        return "name", label
    if expected is not None:
        if type(expected) is not int or not 0 < expected < 2**63 or not db.execute(
            "SELECT 1 FROM service_tasks WHERE service_id=? AND issue_id=? AND name=?",
            (sid, expected, label),
        ).fetchone():
            raise ValueError("Задача изменилась. Откройте настройки заново.")
        return "issue_id", expected
    rows = db.execute(
        "SELECT issue_id FROM service_tasks WHERE service_id=? AND name=? LIMIT 2", (sid, label),
    ).fetchall()
    if not rows:
        raise ValueError(f"Задача «{label}» не найдена.")
    if len(rows) != 1 or rows[0][0] is None:
        raise ValueError("Не удалось однозначно определить задачу.")
    return "issue_id", rows[0][0]


def personal_rule(db, actor, sid, label, *, contact=False):
    """Select one current rule by its task and account, even for legacy catalog entries."""
    from .task_reuse import current_issue_sql

    if member_key_migration.installed(db):
        term = "issue_id=" + current_issue_sql(":sid", ":label")
    else:
        term = "task=:label"
    table, owner = ("responsible_contacts", "telegram_id") if contact else ("user_reminder_texts", "actor_id")
    rows = db.execute(
        f"SELECT rowid FROM {table} WHERE {owner}=:actor AND service_id=:sid AND {term} LIMIT 2",
        {"actor": actor, "sid": sid, "label": label},
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("Не удалось однозначно определить задачу.")
    return rows[0][0] if rows else None


def pair_for_alias(db, sid, name):
    """Only the exact roster alias owns the cascading link, even when aliases share a membership."""
    if member_key_migration.installed(db):
        row = member_key_migration.roster_row(db, sid, name)
        return db.execute(
            "SELECT p.peer_service_id, p.peer_name FROM service_members r "
            "JOIN member_together p ON p.service_id=r.service_id AND p.membership_id=r.membership_id "
            "AND p.roster_row=r.rowid WHERE r.service_id=? AND r.rowid=?", (sid, row),
        ).fetchone()
    return db.execute(
        "SELECT peer_service_id, peer_name FROM member_together WHERE service_id=? AND name=?", (sid, name),
    ).fetchone()


def check_card(db, sid, name, expected):
    """Check the card's original owner under the same lock as its write."""
    if expected is ...:
        return
    from .delivery_key_migration import binding_owner

    if (not member_key_migration.installed(db)
            or (expected is not None and type(expected) is not int)
            or binding_owner(db, sid, name) != expected):
        raise ValueError("Состав изменился. Откройте карточку участника заново.")


def task_revision(db, sid):
    if not member_key_migration.installed(db):
        return None
    return tuple(tuple(r) for r in db.execute(
        "SELECT issue_id,name,enabled,same_week FROM service_tasks WHERE service_id=? ORDER BY issue_id",
        (sid,),
    ))


def check_tasks(db, sid, expected):
    if expected is not None and task_revision(db, sid) != expected:
        raise ValueError("Список задач изменился. Откройте карточку заново.")

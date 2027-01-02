"""One working draft per month. Archives never become approvals or publications."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from . import schedule_plan
from .editor_history import _author
from .schedule_editor import EditorConflict, _EditorSnapshot
from .services import task_day_key


REASONS = {
    "poll": "Архивирован из-за запуска опроса",
    "manual": "Архивирован вручную",
    "restore": "Архивирован при возврате черновика",
    "calculate": "Архивирован при пересчёте",
    "excel": "Архивирован при загрузке из Excel",
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def history(db, sid, month):
    """The caller authorizes the service. Never return raw assignments or Telegram IDs."""
    return [
        {"id": key, "created_at": stamp, "actor": actor, "reason": REASONS[reason]}
        for key, stamp, actor, reason in db.execute(
            "SELECT id,created_at,actor_label,reason FROM schedule_draft_archives "
            "WHERE service_id=? AND month=? ORDER BY id DESC", (sid, month),
        )
    ]


def capture(db, plan, actor, reason, *, launch_id=None):
    """Called under the same write lock as the replacement or retirement of this draft."""
    if not plan or not plan["draft_changed"]:
        return None
    sid, month = plan["service_id"], plan["month"]
    head = None
    if db.projected:
        head = db.execute(
            "SELECT h.version_id FROM plans p JOIN plan_heads h USING(plan_id) "
            "WHERE p.service_id=? AND p.month=? AND h.kind='draft'", (sid, month),
        ).fetchone()
    # The immutable version is the authority for assignment identities. A
    # pre-migration archive remains readable but cannot be restored by label.
    snapshot = {key: plan.get(key) for key in (
        "dates", "tasks", "slots", "days", "last_served", "source", "run_id", "note", "editor_owners", "programme_draft_json",
    )}
    label = _author(db, sid, actor, None, actor is None)
    if actor is not None and label == "Автор неизвестен":
        label = "Администратор"
    return db.execute(
        "INSERT INTO schedule_draft_archives(service_id,month,created_at,actor_id,actor_label,reason,"
        "launch_id,version_id,snapshot_json) VALUES (?,?,?,?,?,?,?,?,?)",
        (sid, month, _now(), actor, label, reason, launch_id, head[0] if head else None, _json(snapshot)),
    ).lastrowid


def retire(db, plan):
    """Discard only the working copy. Keep the approval, delivery references and frozen dates."""
    key = plan["service_id"], plan["month"]
    if plan["approved"] is None:
        if plan["message_ids"] or plan.get("additional_publication") or plan.get("baseline"):
            raise ValueError("У графика осталась публикация. Проверьте её перед архивацией.")
        db.execute("DELETE FROM schedule_plans WHERE service_id=? AND month=?", key)
        return
    db.execute(
        "UPDATE schedule_plans SET programme_draft_json=NULL,dates_json=?,tasks_json=COALESCE(approved_tasks_json,tasks_json),"
        "slots_json=approved_json,days_json=COALESCE(approved_days_json,'{}'),"
        "last_served_json='{}',note=NULL,edited=0,editor_draft=0,editor_owners_json=NULL,"
        "publication_stale=CASE WHEN republish THEN 1 ELSE publication_stale END,"
        "republish=0,updated_at=? WHERE service_id=? AND month=?",
        (_json(list(plan["approved"])), _now(), *key),
    )


def _current_people(db, sid, people):
    """Map verified membership and user IDs to the current planner key, including an account change."""
    accounts = {p["telegram_id"]: p for p in people if p["in_roster"] and p["telegram_id"]}
    result = {}
    for member, user, external in db.execute(
        "SELECT DISTINCT m.membership_id,m.user_id,a.external_id FROM memberships m "
        "JOIN identity_sources x USING(service_id,membership_id,user_id) "
        "JOIN user_accounts a ON a.user_id=m.user_id AND a.account_id=x.account_id "
        "WHERE m.service_id=? AND m.state='active' AND x.retired_at IS NULL "
        "AND x.source_table IN ('service_members','responsible_contacts') "
        "AND a.provider='telegram' AND a.valid_to IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM identity_review r WHERE r.source_id=x.source_id "
        "AND r.resolved_at IS NULL)", (sid,),
    ):
        person = accounts.get(int(external))
        if person:
            marker = (member, user)
            result[marker] = person if marker not in result else None
    return result


def pin_unassigned_history(db, sid, month, people, slots, history):
    """Pin calculated dates while the draft's roster is known, before a name can be reused."""
    assigned = {key for tasks in slots.values() for keys in tasks.values() for key in keys}
    result = dict(history)
    # The planner may have read a legacy spelling. Only an approved event
    # for the same membership and date can turn that into durable history.
    dates, previous = schedule_plan.membership_calendar(db, sid, month, exclude_source=month)
    for (member, _), person in _current_people(db, sid, people).items():
        if not person or person["key"] in assigned or person["key"] not in result:
            continue
        served = result[person["key"]]
        verified = {day.isoformat() for day in dates.get(member, ())}
        if member in previous:
            verified.add(previous[member].isoformat())
        if served in verified:
            parked = schedule_plan._unlinked_one_off(person)
            result[parked] = max(result.get(parked, ""), result.pop(person["key"]))
    return result


def _parked_history(history, people):
    """Keep the original account key even when the owner has no remaining slot."""
    served = {}
    for person in people.values():
        if not person:
            continue
        # Match the verified account chain used by schedule_plan._roster_history.
        # Storing a bare roster key here would let a future namesake inherit it.
        for account in (person["telegram_id"], *person.get("previous_telegram_ids", ())):
            parked = schedule_plan._unlinked_one_off(dict(person, telegram_id=account))
            if parked in history:
                served[parked] = history[parked]
    return served


def _restore(snapshot, archive_id):
    db, sid, month = snapshot.db, snapshot.service["id"], snapshot.month
    if type(archive_id) is not int or not 0 < archive_id < 2**63:
        raise ValueError("Выберите архивный черновик.")
    row = db.execute(
        "SELECT version_id,snapshot_json FROM schedule_draft_archives "
        "WHERE service_id=? AND month=? AND id=?", (sid, month, archive_id),
    ).fetchone()
    if not row or not row["version_id"] or not db.projected:
        raise ValueError("Нет подтверждённых данных этой версии. Выберите другой черновик.")
    archived = json.loads(row["snapshot_json"])
    people = _current_people(db, sid, snapshot.people)
    slots = {day: {} for day in archived["dates"]}
    served = _parked_history(archived["last_served"], people)
    days, names, owners = {}, {}, []
    removed = 0
    original = {day: {} for day in archived["slots"]}
    for item in db.execute(
        "SELECT a.*,i.name AS current_task,i.state,EXISTS(SELECT 1 FROM identity_sources x "
        "WHERE x.service_id=i.service_id AND x.issue_id=i.issue_id AND x.retired_at IS NULL "
        "AND x.source_table IN ('service_tasks','services')) AS current_issue, "
        "EXISTS(SELECT 1 FROM membership_issues l "
        "WHERE l.service_id=a.service_id AND l.membership_id=a.membership_id "
        "AND l.issue_id=a.issue_id AND l.origin!='same_week') AS eligible FROM assignments a "
        "JOIN plan_versions v USING(service_id,version_id) JOIN plans p USING(service_id,plan_id) "
        "JOIN issues i USING(service_id,issue_id) "
        "WHERE a.service_id=? AND p.month=? AND v.kind='draft' AND a.version_id=? "
        "ORDER BY a.task_position,a.position", (sid, month, row["version_id"]),
    ):
        if item["state"] != "active" or not item["current_issue"]:
            raise ValueError("Задача из архива отключена или удалена. Проверьте задачи служения.")
        day, task, old = item["source_day"], item["current_task"], item["task_name"]
        if day not in slots or day not in original:
            raise ValueError("Даты архивного черновика не совпадают.")
        names[old] = task
        target = slots[day].setdefault(task, [])
        source = original[day].setdefault(old, [])
        key = item["person_key"]
        if key is None:
            continue
        source.append(key)
        person = people.get((item["membership_id"], item["user_id"]))
        if item["resolution"] != "verified" or not item["eligible"] or not person or task not in person["tasks"]:
            removed += 1
            continue
        current = person["key"]
        if current in target:
            raise ValueError("Проверьте повторное назначение в архивном черновике.")
        target.append(current)
        owners.append({"sunday": day, "task": task, "key": current, "name": person["name"],
                       "telegram_id": person["telegram_id"]})
        overrides = archived["days"].get(day, {})
        for old_key, new_key in ((key, current), (task_day_key(key, old), task_day_key(current, task))):
            if old_key in overrides:
                days.setdefault(day, {})[new_key] = overrides[old_key]
        if key in archived["last_served"] and schedule_plan._FORMER_SUFFIX not in key:
            served[current] = archived["last_served"][key]
    if original != archived["slots"] or not names:
        raise ValueError("Не удалось подтвердить назначения архивного черновика.")
    catalog = snapshot.registry.plan_tasks(sid, connection=db)
    tasks = schedule_plan.plan_tasks(snapshot.registry, sid, catalog=catalog)
    if not set(names.values()) <= {role["name"] for role in tasks}:
        raise ValueError("Состав задач изменился. Проверьте задачи служения.")
    # Keep period information that is specific to the archived month.
    former = {names[t["name"]]: t for t in archived["tasks"] if isinstance(t, dict) and t["name"] in names}
    for role in tasks:
        saved = former.get(role["name"], {})
        for field in ("window", "default_day", "skip_dates"):
            if field in saved:
                role[field] = saved[field]
    return {"dates": archived["dates"], "slots": slots, "tasks": tasks, "days": days,
            "programme": archived.get("programme_draft_json"),
            "last_served": served, "note": archived["note"], "source": archived["source"], "owners": owners}, removed


def _preview(snapshot, archive_id):
    current = snapshot.stored
    if archive_id is None:
        if not current or not current["draft_changed"]:
            raise ValueError("Нет активного черновика.")
        return "Архивировать черновик? Утверждённый график и опрос сохранятся.", None
    plan, removed = _restore(snapshot, archive_id)
    lines = ["Вернуть черновик из архива?"]
    if current and current["draft_changed"]:
        lines.append("Текущий черновик будет перенесён в архив.")
    if removed:
        lines.append(f"Мест без подтверждённого участника или допуска — {removed}. Они останутся свободными.")
    by_key = {person["key"]: person for person in snapshot.people}
    for day, tasks in plan["slots"].items():
        lines.append(day)
        for task in tasks:
            labels = []
            for moment, key in schedule_plan.task_moments(plan, by_key, day, task):
                suffix = f" ({moment:%d.%m})" if moment.isoformat() != day else ""
                labels.append(schedule_plan.assignment_name(key) + suffix)
            lines.append(f"{task} — " + (", ".join(labels) or "свободно"))
    return "\n".join(lines), plan


def prepare(registry, actor, sid, month, archive_id=None):
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        snapshot = _EditorSnapshot(registry, db, actor, sid, month)
        text, plan = _preview(snapshot, archive_id)
        version = registry.schedule_plan_version([actor, archive_id, snapshot.version(), plan])
        return text, {"archive_id": archive_id, "version": version}


def commit(registry, actor, sid, month, *, archive_id, version):
    with registry._connection(actor=actor, origin="archive" if archive_id is None else "restore") as db:
        db.execute("BEGIN IMMEDIATE")
        snapshot = _EditorSnapshot(registry, db, actor, sid, month)
        _, plan = _preview(snapshot, archive_id)
        if version != registry.schedule_plan_version([actor, archive_id, snapshot.version(), plan]):
            raise EditorConflict("График изменился. Откройте предпросмотр заново.")
        saved = capture(db, snapshot.stored, actor, "manual" if plan is None else "restore")
        if plan is None:
            retire(db, snapshot.stored)
        else:
            run = snapshot.run
            run_id = run["id"] if run and run["status"] in ("open", "closed") else None
            db.execute(
                "INSERT INTO schedule_plans(service_id,month,run_id,source,dates_json,tasks_json,slots_json,"
                "days_json,last_served_json,note,edited,editor_draft,editor_owners_json,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,1,1,?,?) ON CONFLICT(service_id,month) DO UPDATE SET "
                "run_id=excluded.run_id,source=excluded.source,dates_json=excluded.dates_json,"
                "tasks_json=excluded.tasks_json,slots_json=excluded.slots_json,days_json=excluded.days_json,"
                "last_served_json=excluded.last_served_json,note=excluded.note,edited=1,editor_draft=1,"
                "editor_owners_json=excluded.editor_owners_json,updated_at=excluded.updated_at",
                (sid, month, run_id, plan["source"], _json(plan["dates"]), _json(plan["tasks"]),
                 _json(plan["slots"]), _json(plan["days"]), _json(plan["last_served"]), plan["note"],
                 _json(plan["owners"]), _now()),
            )
            db.execute("UPDATE schedule_plans SET programme_draft_json=? WHERE service_id=? AND month=?",
                       (plan["programme"], sid, month))
        registry._audit(db, actor, "draft_archive" if plan is None else "draft_restore", sid,
                        {"month": month, "archived": saved, "restored": archive_id})
    return {"saved": True}

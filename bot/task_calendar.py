"""Monthly task rules. Frozen omissions travel with the draft/approved task snapshot."""
from __future__ import annotations

import json
from contextlib import nullcontext


class CalendarError(ValueError):
    """The poll may be retried after the administrator corrects the dates."""


def install(db):
    # Append-only decisions. A missing row differs from an explicitly empty month.
    db.execute("""CREATE TABLE IF NOT EXISTS task_calendar_revisions (
        revision INTEGER PRIMARY KEY AUTOINCREMENT,
        service_id TEXT NOT NULL, issue_id INTEGER NOT NULL,
        month TEXT NOT NULL CHECK (length(month)=7),
        frequency TEXT NOT NULL CHECK (frequency IN ('every','selected')),
        dates_json TEXT NOT NULL CHECK (json_valid(dates_json)),
        selected_json TEXT NOT NULL CHECK (json_valid(selected_json)),
        actor INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(service_id,issue_id) REFERENCES issues(service_id,issue_id)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS calendar_issue_revision
                  ON task_calendar_revisions(service_id,issue_id,revision DESC)""")


def revision(db, sid):
    if not getattr(db, "projected", False):
        return 0
    return db.execute("SELECT max(revision) FROM task_calendar_revisions WHERE service_id=?", (sid,)).fetchone()[0] or 0


def sundays(month):
    from .readiness import month_sundays
    return [day.isoformat() for day in month_sundays(*map(int, month.split("-")))]


def read(db, sid, month, tasks):
    dates = sundays(month)
    for task in tasks:
        params = (sid, int(task["key"]))
        row = db.execute(
            "SELECT frequency FROM task_calendar_revisions WHERE service_id=? AND issue_id=? "
            "ORDER BY revision DESC LIMIT 1", params,
        ).fetchone()
        selected = row and row[0] == "selected"
        task.update(frequency="selected" if selected else "every", selected=dates)
        if selected:
            choice = db.execute(
                "SELECT dates_json,selected_json FROM task_calendar_revisions "
                "WHERE service_id=? AND issue_id=? AND month=? AND revision>COALESCE(("
                "SELECT max(revision) FROM task_calendar_revisions WHERE service_id=? AND issue_id=? "
                "AND frequency='every'),0) ORDER BY revision DESC LIMIT 1", (*params, month, *params),
            ).fetchone()
            task["selected"] = json.loads(choice[1]) if choice and json.loads(choice[0]) == dates else None
    return dates


def validate(tasks, dates):
    for day in dates:
        active = {t["name"] for t in tasks if day not in t.get("skip_dates", ())}
        for task in tasks:
            anchors = task.get("requires_any")
            if (task["name"] in active and anchors and task.get("dependency_mode") != "preferred"
                    and not active.intersection(anchors)):
                raise CalendarError(f"{day} · {task['name']} — выберите дату хотя бы одной основной задачи.")


def apply(registry, sid, month, tasks, *, connection=None, launching=False):
    """Apply the latest decisions before allocation, never to an existing approval."""
    if not hasattr(registry, "_connection"):
        return tasks
    with nullcontext(connection) if connection is not None else registry._connection(notify=False) as db:
        if not revision(db, sid):
            return tasks
        if not db.in_transaction:
            db.execute("BEGIN")
        catalog = registry.list_service_tasks(sid, connection=db, include_ids=True)
        dates = read(db, sid, month, catalog)
    result = [dict(t) for t in tasks]
    for item in catalog:
        if not item["enabled"] or item["frequency"] != "selected":
            continue
        if item["selected"] is None:
            raise CalendarError(f"Укажите даты задачи «{item['name']}» за {month} в разделе «Даты задач».")
        for role in result:
            if role["name"] == item["name"]:
                role["skip_dates"] = [d for d in dates if d not in item["selected"]]
    validate(result, dates)
    if launching and result and all(len(t.get("skip_dates", ())) == len(dates) for t in result):
        raise CalendarError("В этом месяце не выбрана ни одна дата задач. Опрос не запущен.")
    return result


def check_slots(tasks, slots):
    for role in tasks:
        for day in role.get("skip_dates", ()):
            if slots.get(day, {}).get(role["name"]):
                raise ValueError(f"{day} · {role['name']} — на эту дату задача не нужна.")


def save(snapshot, actor, task, data, *, mode_only=False):
    from . import draft_archive, identity_plans, schedule_editor
    db, registry = snapshot.db, snapshot.registry
    sid, month = snapshot.service["id"], snapshot.month
    dates = sundays(month)
    name = task["name"]
    chosen = data.get("selected")
    mode = data.get("frequency")
    if type(data.get("draft", False)) is not bool:
        raise ValueError("Проверьте назначение календаря.")
    if mode not in ("selected", "every") or not isinstance(chosen, list) or (not mode_only and not task["enabled"]):
        raise ValueError("Проверьте режим и задачу.")
    if any(d not in dates for d in chosen) or len(set(chosen)) != len(chosen):
        raise ValueError("Проверьте даты служения.")
    chosen = dates if mode == "every" else sorted(chosen)
    if not mode_only and not chosen and data.get("confirm_empty") is not True:
        raise ValueError("Подтвердите пропуск всего месяца.")
    omitted = [d for d in dates if d not in chosen]
    stored = snapshot.stored
    if mode_only and mode == "selected":
        chosen = None
    if not mode_only and data.get("draft") is True:
        if not stored:
            raise ValueError("График ещё не составлен.")
        if not schedule_editor.plan_current(snapshot.run, stored) or (snapshot.run or {}).get("status") == "open":
            raise ValueError("Сохраните даты для следующего расчёта.")
        identity_plans.require_current_tasks(db, sid, month, [name])
        if stored["draft_changed"]:
            plan = schedule_editor._draft_view(stored, snapshot.people)
        else:
            plan, errors = schedule_editor._approved(registry, db, stored, snapshot.people)
            if errors:
                raise ValueError(errors[0])
        role = next((t for t in plan["tasks"] if t["name"] == name), None)
        if role is None or sorted(plan["dates"]) != dates:
            raise ValueError("Состав задач или даты изменились. Пересчитайте график.")
        if role.get("skip_dates", []) == omitted:
            return {"saved": True, "draft": False}
        if omitted and any(plan["slots"].get(d, {}).get(name) for d in omitted) and data.get("confirm_remove") is not True:
            raise ValueError("Подтвердите снятие назначений.")
        draft_archive.capture(db, stored, actor, "manual")
        role["skip_dates"] = omitted
        validate(plan["tasks"], dates)
        for day in omitted:
            schedule_editor._assign(plan, day, name, [])
        db.execute("UPDATE schedule_plans SET tasks_json=? WHERE service_id=? AND month=?",
                   (json.dumps(plan["tasks"], ensure_ascii=False), sid, month))
        registry.save_editor_draft(db, plan, snapshot.people, edited=True)
        registry._audit(db, actor, "draft_calendar_updated", sid, {
            "issue_id": int(task["key"]), "month": month, "after": chosen, "origin": "web",
        })
        return {"saved": True, "draft": True}
    cursor = db.execute(
        "INSERT INTO task_calendar_revisions(service_id,issue_id,month,frequency,dates_json,selected_json,actor)"
        " VALUES(?,?,?,?,?,?,?)", (sid, int(task["key"]), month, mode, json.dumps(dates), json.dumps(chosen), actor),
    )
    registry._audit(db, actor, "task_calendar_updated", sid, {
        "issue_id": int(task["key"]), "month": month, "revision": cursor.lastrowid, "origin": "web",
        "before": task["selected"], "after": chosen, "frequency": mode, "draft": False,
    })
    return {"saved": True, "draft": False}

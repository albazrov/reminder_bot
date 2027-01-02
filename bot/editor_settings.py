"""Service-wide poll and publication preferences in an editor transaction."""
from __future__ import annotations

import base64
from datetime import datetime
from zoneinfo import ZoneInfo

from . import member_key_migration, readiness, schedule_plan
from .service_registry import READINESS_PHRASES, READINESS_TEMPLATES
from .team_links import pair_members
from .ui import plain_text


READS = ("settings", "text_preview", "view_preview")
WRITES = ("text_save", "view_save", "poll_save")
_VIEW_FIELDS = ("format", "show_changes", "update", "switch")
_POLL_FIELDS = (
    "enabled", "start_time", "duration_days", "deadline_time", "remind_days", "reverse_poll",
    "day_from", "day_to", "month_min", "month_max", "allocation_priority",
)


def _poll_people(db, sid):
    # Contacts without a roster row cannot have a personal day. The catalog
    # also excludes ambiguous owners, as in the team editor.
    migrated = member_key_migration.installed(db)
    members = pair_members(db, [sid]) if db.projected else {}
    legacy = {row["local_name"]: mid for (_, mid), row in members.items()} if not migrated else {}
    roster = {}
    column = "membership_id" if migrated else "NULL"
    for rowid, mid, name, day, account in db.execute(
        f"SELECT rowid, {column}, name, day_offset, telegram_id FROM service_members WHERE service_id=? "
        "AND (in_list=1 OR source!='excel') ORDER BY in_list DESC, rowid", (sid,),
    ):
        if db.projected:
            mid = mid if migrated else legacy.get(name)
            member = members.get((sid, mid))
            if member is None or member["local_name"] != name:
                continue
            key, owner = str(mid), mid
        else:
            key = f"row:{rowid}"
            owner = ("telegram", account) if account else ("row", rowid)
        person = roster.setdefault(owner, {"key": key, "name": name, "day": day})
        if person["day"] is None:
            person["day"] = day
    return list(roster.values())


def _save_poll(registry, db, actor, sid, settings, poll):
    if (type(poll) is not dict or set(poll) != {*_POLL_FIELDS, "format", "people"}
            or type(poll["format"]) is not str or poll["format"] not in readiness.POLL_FORMAT_LABELS
            or type(poll["people"]) is not list):
        raise ValueError("Проверьте параметры опроса.")
    if (type(poll["remind_days"]) is not int or type(poll["duration_days"]) is not int
            or poll["remind_days"] >= poll["duration_days"]):
        raise ValueError("Напоминание должно быть раньше срока ответа.")
    if any(type(poll[k]) is not str or not poll[k].isascii() for k in ("start_time", "deadline_time")):
        raise ValueError("Время должно быть в формате HH:MM.")
    roster = {p["key"]: p for p in _poll_people(db, sid)}
    changed = []
    for entry in poll["people"]:
        if (type(entry) is not dict or set(entry) != {"key", "day"} or type(entry["key"]) is not str
                or entry["key"] not in roster or entry["day"] is not None and type(entry["day"]) is not int):
            raise ValueError("Проверьте личные дни участников.")
        person = roster.pop(entry["key"])
        if person["day"] != entry["day"]:
            changed.append((person, entry["day"]))
    if roster:
        raise ValueError("Состав изменился. Откройте настройки заново.")
    changes = {key: poll[key] for key in _POLL_FIELDS}
    changes.update(dates_only=poll["format"] != "tasks", hide_poll_task_names=poll["format"] == "plain")
    settings.update(registry.set_readiness_settings(actor, sid, connection=db, **changes))
    for person, day in changed:
        mid = int(person["key"]) if member_key_migration.installed(db) else None
        registry.set_service_member_day(actor, sid, person["name"], day, membership_id=mid, connection=db)


def _view(service):
    values = {name: service["schedule_publication_" + name] for name in _VIEW_FIELDS}
    values["show_changes"] = bool(values["show_changes"])
    return values


def _validate_view(view):
    if (type(view) is not dict or set(view) != set(_VIEW_FIELDS)
            or view["format"] not in schedule_plan.PUBLICATION_FORMATS
            or type(view["show_changes"]) is not bool
            or view["update"] not in ("edit", "new") or view["switch"] not in ("replace", "add")):
        raise ValueError("Проверьте параметры отправки графика.")


def _view_preview(service, stored, view):
    proposed = {**service, **{"schedule_publication_" + key: value for key, value in view.items()}}
    lines = [
        "Формат — " + ("текст" if view["format"] == "text" else "картинка"),
        "Показать изменения — " + ("да" if view["show_changes"] else "нет"),
        "Обновление — " + ("редактировать сообщение" if view["update"] == "edit"
                           else "отправить новое и удалить старое"),
        "При смене вида — " + ("заменить прежний формат" if view["switch"] == "replace" else "оставить оба"),
    ]
    if stored and stored.get("approved") and service.get("group_chat_id"):
        modes = schedule_plan.publication_modes(proposed, stored, view["format"], approved_only=True)
        action = schedule_plan.publication_preview_action(proposed, stored, modes)
        if action:
            lines.append(action)
    return "\n".join(lines)


def _example(registry, service, month, stored, settings, people, view):
    """Render a read-only sample with the proposed settings, without preparing a send."""
    from .schedule_png import render_month_png
    from .task_calendar import sundays

    proposed = {**service, **{"schedule_publication_" + k: v for k, v in view.items()}}
    result = {"preview": _view_preview(service, stored, view)}
    working = bool(stored and (stored["draft_changed"] or stored["approved"] is None))
    update = (stored["approved"] is not None and view["show_changes"] if working
              else schedule_plan.publication_is_update(registry, proposed, stored))
    if not stored:
        title = f"{service['name']} · {month} · Пример"
        day = datetime.fromisoformat(sundays(month)[0]).strftime("%d.%m")
        result["source"] = "Графика пока нет. Показаны условные данные."
        if view["format"] == "png":
            png = render_month_png(title, [("Служение", 2)], [([day], [["Задача", "Анна"]])])
        else:
            result["sample"] = f"{title}\n{day}\nЗадача · Анна"
    else:
        result["source"] = "Сохранённый черновик" if working else "Утверждённый график"
        if view["format"] == "png":
            png = schedule_plan.plan_png(registry, stored, working=working)
        elif not working and (service.get("group_chat_id") or service.get("max_chat_id")):
            result["sample"] = plain_text(schedule_plan.approved_publication_preview(
                registry, proposed, stored, people=people))
        else:
            shown = schedule_plan.draft_display(stored, people) if working else stored
            visible = schedule_plan.visible_schedule(registry, shown, working=working)
            result["sample"] = plain_text(schedule_plan.publication_text(
                proposed, visible, people, (settings["day_from"], settings["day_to"]), settings, update=update))
    if view["format"] == "png":
        result["caption"] = plain_text(schedule_plan.publication_title(proposed, month, update, settings))
        result["png"] = base64.b64encode(png).decode("ascii")
    return result


def _save_view(registry, db, actor, service, view):
    current = _view(service)
    sid = service["id"]
    if current["format"] != view["format"]:
        registry.set_schedule_publication_format(actor, sid, view["format"], connection=db)
    if current["show_changes"] != view["show_changes"]:
        registry.set_schedule_publication_show_changes(actor, sid, view["show_changes"], connection=db)
    for name in ("update", "switch"):
        if current[name] != view[name]:
            registry.set_schedule_publication_policy(actor, sid, name, view[name], connection=db)


def _text_change(settings, kind, value):
    if (not isinstance(kind, str) or value is not None and (
            not isinstance(value, str) or any(0xD800 <= ord(char) <= 0xDFFF for char in value))):
        raise ValueError("Проверьте текст шаблона.")
    if kind in READINESS_TEMPLATES:
        return {READINESS_TEMPLATES[kind][0]: value}
    if not kind.startswith("ph.") or kind[3:] not in READINESS_PHRASES:
        raise ValueError("Неизвестный шаблон.")
    phrases = dict(settings["phrases"])
    if value is None:
        phrases.pop(kind[3:], None)
    else:
        phrases[kind[3:]] = value
    return {"phrases": phrases}


def _text_preview(registry, db, service, month, settings, people, kind, range_poll):
    if kind in ("pub", "pubupd"):
        return schedule_plan.publication_title(service, month, kind == "pubupd", settings)
    # Poll templates always describe the upcoming poll, even in another schedule month.
    tz = getattr(registry, "timezone", None) or ZoneInfo("Europe/Moscow")
    now = datetime.now(tz)
    year, number = readiness.target_month(now.date())
    if kind.startswith("ph."):
        text = readiness.phrase(settings, kind[3:])
        if kind == "ph.free_days":
            examples = readiness.month_sundays(year, number)[:2]
            return "Пример: " + readiness.render_template(text, days=", ".join(day.strftime("%d.%m") for day in examples))
        return text
    key = f"{year:04d}-{number:02d}"
    field = READINESS_TEMPLATES[kind][0]
    value = settings[field]
    if kind == "q":
        return readiness.question_text(service, year, number, value, settings["reverse_poll"], range_poll=range_poll)
    if kind == "done":
        return readiness.closed_text(service, {"month": key}, value)
    run = registry.get_readiness_run(service["id"], key, connection=db)
    deadline = readiness.preview_deadline(run, settings, year, number, now)
    if kind == "intro":
        return readiness.intro_text(
            service, people, year, number, deadline, tz, value,
            readiness.phrase(settings, "own_days"), settings["reverse_poll"], range_poll=range_poll,
        )
    return readiness.reminder_text(service, {"month": key, "deadline": deadline.isoformat()}, tz, value,
                                   chat=kind == "chat")


def _texts(service, settings, range_poll):
    defaults = {}
    if settings["reverse_poll"]:
        defaults = {"intro": readiness.DEFAULT_READINESS_INTRO_REVERSE, "q": readiness.DEFAULT_READINESS_QUESTION_REVERSE}
    elif range_poll and service["id"] == "office_cleaning":
        defaults = {"intro": readiness.DEFAULT_READINESS_RANGE_INTRO, "q": readiness.DEFAULT_READINESS_RANGE_QUESTION}
    for kind, (field, default, fields, limit, title) in READINESS_TEMPLATES.items():
        yield {"kind": kind, "title": title, "fields": sorted(fields), "limit": limit,
               "default": defaults.get(kind, default), "value": settings[field]}
    for name, (default, fields, limit, title) in READINESS_PHRASES.items():
        yield {"kind": "ph." + name, "title": title, "fields": sorted(fields), "limit": limit,
               "default": default, "value": settings["phrases"].get(name)}


def handle(registry, db, actor, service, month, stored, settings, people, payload):
    """The editor already verified the actor and version in this transaction."""
    action = payload["action"]
    sid = service["id"]
    required = {"action", "version"}
    if action in ("view_save", "view_preview"):
        required.add("view")
    elif action in ("text_save", "text_preview"):
        required.update(("kind", "value"))
    elif action == "poll_save":
        required.add("poll")
    if set(payload) != required:
        raise ValueError("Проверьте параметры запроса.")
    if action == "poll_save":
        _save_poll(registry, db, actor, sid, settings, payload["poll"])
    tasks = registry.plan_tasks(sid, connection=db)
    range_poll = readiness.uses_window_options(tasks, settings)
    if "view" in payload:
        view = payload["view"]
        _validate_view(view)
        if action == "view_preview":
            return _example(registry, service, month, stored, settings, people, view)
        _save_view(registry, db, actor, service, view)
        service.update(registry.editor_service(db, sid))
    elif "kind" in payload:
        changes = _text_change(settings, payload["kind"], payload["value"])
        if action == "text_preview":
            proposed = {**settings, **changes}
            registry.validate_readiness_texts(proposed)
            preview = _text_preview(registry, db, service, month, proposed, people, payload["kind"], range_poll)
            return {"preview": plain_text(preview)}
        settings.update(registry.set_readiness_settings(actor, sid, connection=db, **changes))
    poll = {key: settings[key] for key in _POLL_FIELDS}
    poll.update(format=readiness.poll_format(settings), people=_poll_people(db, sid))
    running = db.execute(
        "SELECT 1 FROM readiness_runs WHERE service_id=? AND status='open' AND month NOT LIKE '%#%' LIMIT 1",
        (sid,),
    ).fetchone()
    return {"view": _view(service), "texts": list(_texts(service, settings, range_poll)),
            "poll": poll, "has_chat": bool(service["group_chat_id"]), "running": bool(running),
            "window_options": len(tasks) == 1 and tasks[0]["day"] is None}

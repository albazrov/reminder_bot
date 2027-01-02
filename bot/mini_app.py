"""Authenticated navigation and configuration over the bot's own registry."""
import asyncio
import logging
import os
from datetime import datetime
from functools import partial
from pathlib import Path

from aiohttp import web

from . import assembly, draft_archive, editor_bridge, readiness, schedule_plan, task_calendar
from .notifier import TELEGRAM_TEXT_LIMIT
from .service_registry import ServiceRegistry, DEFAULT_GROUP_TEMPLATE, DEFAULT_ADMIN_REPORT_TEMPLATE, DEFAULT_TASK_TEMPLATE
from .ui import plain_text
from .schedule_editor import _EditorSnapshot

LOG = logging.getLogger("reminder_bot.debug.mini")


def directory(registry, actor, owner, tz):
    now = datetime.now(tz)
    months = []
    for offset in range(3):
        year, month = divmod(now.year * 12 + now.month - 1 + offset, 12)
        months.append(f"{year:04d}-{month + 1:02d}")
    with registry._connection(notify=False) as db:
        rows = db.execute(
            "SELECT id,name,enabled FROM services s WHERE archived=0 AND "
            "(EXISTS (SELECT 1 FROM super_admins WHERE telegram_id=?) OR "
            "EXISTS (SELECT 1 FROM service_admins WHERE service_id=s.id AND telegram_id=?)) "
            "ORDER BY name,id", (actor, actor),
        ).fetchall()
        if not any(r["id"] == "assembly" for r in rows) and assembly.allowed(db, actor):
            rows.extend(db.execute("SELECT id,name,enabled,1 AS scoped FROM services "
                                   "WHERE id='assembly' AND enabled=1 AND archived=0"))
        if not rows:
            raise PermissionError
        super_admin = db.execute("SELECT 1 FROM super_admins WHERE telegram_id=?", (actor,)).fetchone()
        system = None
        if actor == owner:
            from .system_info import local_resources
            system = {**local_resources(Path(__file__).parent), "timezone": str(tz)}
        return {"posters": bool(os.getenv("REMINDER_POSTER_ROOT")), "system": system, "services": [dict(row) for row in rows], "months": months, "journal": actor == owner,
                "super_admin": bool(super_admin)}


def configuration(registry, actor, sid, month, payload):
    writing = payload["action"] != "info"
    with registry._connection(notify=writing) as db:
        db.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
        snapshot = _EditorSnapshot(registry, db, actor, sid, month)
        revision = snapshot.version()
        service = next(s for s in registry.list_services(connection=db) if s["id"] == sid)
        tasks = registry.list_service_tasks(sid, connection=db, include_ids=True)
        dates = task_calendar.read(db, sid, month, tasks)
        people = snapshot.people
        personal = registry.list_service_user_reminder_schedules(actor, sid, connection=db)
        for task in tasks:
            name = task["name"]
            task["assigned"] = [p["name"] for p in people if name in p["tasks"]]
            task["count"] = len(task["assigned"])
            task["template"] = service["personal_templates"].get(name)
            task["rules"] = [
                {"days": r["reminder_days"], "time": r["reminder_time"],
                 "enabled": bool(r["schedule_enabled"]), "name": r["short_name"] or r["name"],
                 "notifications": r["notifications_enabled"]} for r in personal if str(r["issue_id"]) == task["key"]
            ]
        settings, plan, run = snapshot.settings, snapshot.stored, snapshot.run
        version = registry.schedule_plan_version([revision, service, tasks])
        if writing:
            if payload.get("version") != version:
                raise ValueError("Данные изменились. Обновите страницу.")
            if payload["action"] == "calendar":
                task = next((t for t in tasks if t["key"] == payload.get("key")), None)
                if not task:
                    raise ValueError("Выберите задачу служения.")
                return task_calendar.save(snapshot, actor, task, payload)
            _save(registry, db, actor, service, tasks, payload)
            if payload["action"] == "task" and "frequency" in payload:
                task = next(t for t in tasks if t["key"] == payload["key"])
                if payload["frequency"] != task["frequency"]:
                    task_calendar.save(snapshot, actor, task, {"frequency": payload["frequency"],
                                                             "selected": []}, mode_only=True)
            return {"saved": True}
        answered, total = snapshot.poll_counts()
        poll = None
        if run and run["status"] != "skipped":
            poll = {"open": run["status"] == "open", "deadline": run["deadline"],
                    "answered": answered}
        admins = []
        if db.execute("SELECT 1 FROM super_admins WHERE telegram_id=?", (actor,)).fetchone():
            admins = [r[0] or "Администратор" for r in db.execute(
                "SELECT display_name FROM service_admins WHERE service_id=? ORDER BY display_name", (sid,)
            )]
        calendar = []
        if plan:
            for day in plan["dates"]:
                slots = plan["slots"].get(day, {})
                assigned = {person for keys in slots.values() for person in keys}
                missing = sum(
                    max(0, task.get("needed", 1) - len(slots.get(task["name"], ())))
                    for task in plan["tasks"] if not task.get("requires_any") and day not in task.get("skip_dates", ())
                )
                calendar.append({"day": day, "count": len(assigned), "missing": missing,
                                 "assignments": sum(map(len, slots.values()))})
        return {"dates": dates, "calendar": calendar, "admins": admins, "version": version, "editor_version": revision, "archive": draft_archive.history(db, sid, month),
                "tasks": tasks, "reminders": service["group_reminders"],
                "report": service.get("admin_report_template"), "report_builtin": DEFAULT_ADMIN_REPORT_TEMPLATE,
                "task_builtin": DEFAULT_TASK_TEMPLATE, "ttl": service.get("group_reminder_ttl_hours"),
                "default": service["group_template"], "builtin": DEFAULT_GROUP_TEMPLATE,
                "channels": [label for label, key in (("Telegram", "group_chat_id"), ("MAX", "max_chat_id"))
                             if service.get(key)], "poll": poll, "duration": settings["duration_days"],
                "count": total, "can_launch": run is None and bool(service["group_chat_id"]),
                "draft": bool(plan and plan["draft_changed"]), "approved": bool(plan and plan["approved"] is not None)}


def _save(registry, db, actor, service, tasks, data):
    action = data["action"]
    sid = service["id"]
    by_id = {t["key"]: t for t in tasks}
    task = by_id[data["key"]]["name"] if data.get("key") is not None else None
    if action == "default":
        registry.set_service_default_template(actor, sid, data["body"], connection=db)
    elif action == "report":
        registry.set_admin_report_template(actor, sid, data["body"], connection=db)
    elif action == "group":
        if data["id"] is None:
            if type(data.get("enabled", True)) is not bool:
                raise ValueError("Проверьте статус.")
            rid = registry.add_group_reminder(
                actor, sid, data["days"], data["time"], data["body"], task=task,
                issue_id=int(data["key"]) if task is not None else None, connection=db,
            )
            if not data.get("enabled", True):
                registry.update_group_reminder(actor, rid, enabled=False, connection=db)
        else:
            rid = data["id"]
            if type(rid) is not int or not any(r["id"] == rid for r in service["group_reminders"]):
                raise PermissionError
            if task is not None and not any(r["id"] == rid and r["task"] == task for r in service["group_reminders"]):
                raise ValueError("Задача напоминания изменилась.")
            if type(data["enabled"]) is not bool:
                raise ValueError("Проверьте статус.")
            registry.update_group_reminder(actor, rid, data["days"], data["time"], data["body"],
                                           data["enabled"], connection=db)
        registry.set_group_reminder_ttl(actor, rid, data["ttl"], connection=db)
    elif task is None:
        raise ValueError("Выберите задачу.")
    elif action == "personal":
        templates = dict(service["personal_templates"])
        if data["body"] is None:
            templates.pop(task, None)
        else:
            templates[task] = data["body"]
        registry.set_service_personal_templates(actor, sid, templates, connection=db)
    elif action == "dependency":
        keys = data["anchors"]
        if not isinstance(keys, list) or data["mode"] not in ("required", "preferred", None) or bool(keys) != bool(data["mode"]):
            raise ValueError("Выберите тип связи и основные задачи.")
        registry.set_task_dependency(actor, sid, task, [by_id[k]["name"] for k in keys],
                                     mode=data["mode"], connection=db)
    elif action == "task":
        old = by_id[data["key"]]
        for field, setter in (("enabled", registry.set_service_task_enabled),
                              ("difficulty", registry.set_service_task_difficulty),
                              ("show_schedule_label", registry.set_service_task_schedule_label),
                              ("day_offset", registry.set_service_task_day)):
            if data[field] != old[field]:
                setter(actor, sid, task, data[field], connection=db, issue_id=int(old["key"]))
        if (data["min"], data["max"]) != (old["people_needed"], old["people_max"]):
            registry.set_service_task_people_needed(actor, sid, task, data["min"], data["max"],
                                                    connection=db, issue_id=int(old["key"]))
    else:
        raise ValueError("Неизвестная настройка.")


async def prepare(registry, actor, sid, month, kind, tz):
    """Preview using the same planning, Excel and Telegram functions as chat commands."""
    from datetime import date, timedelta
    from . import together_approval
    from .month_summary import month_end

    registry.require_active_service_editor(actor, sid)
    year, number = map(int, month.split("-"))
    now = datetime.now(tz)
    service = registry.get_service(sid)
    stored = registry.get_schedule_plan(sid, month)
    current = registry.get_readiness_run(sid, month)
    settings = registry.get_readiness_settings(sid)
    people = registry.readiness_people(sid)
    loader = getattr(getattr(registry, "web_context", None), "load_upcoming_service_events", None)
    if kind == "launch":
        if current or (year, number) != readiness.target_month(now.date()) or not service["group_chat_id"]:
            raise ValueError("Для запуска нужен привязанный чат и следующий месяц без опроса.")
        deadline = readiness.manual_deadline(now, settings)
        options = readiness.poll_options(registry, sid, year, number)
        ranged = any("window" in option for option in options)
        intro = readiness.intro_text(service, people, year, number, deadline, tz,
                                     settings.get("intro_template"), readiness.phrase(settings, "own_days"),
                                     settings["reverse_poll"], range_poll=ranged)
        note = readiness.grouped_options_note(options)
        if note and not settings.get("intro_template"):
            intro += "\n\n" + note
        question = readiness.question_text(service, year, number, settings.get("question_template"),
                                            settings["reverse_poll"], range_poll=ranged)
        return "\n".join([plain_text(intro), "", question, *[o["label"] for o in options],
                          readiness.AVAILABLE_ALL_LABEL, readiness.phrase(settings, "cant")]), deadline
    if kind == "close" and current and current["status"] == "open":
        return "Остановить опрос и отправить итог администраторам?", current
    if kind == "excel":
        if not loader:
            raise ValueError("Загрузка с Яндекс Диска недоступна.")
        first = date(year, number, 1)
        source = {}
        events = await loader(force=True, since=first - timedelta(days=6),
                              until=month_end(year, number) + timedelta(days=6),
                              with_replacements=False, excel_only=True, source_out=source,
                              excel_candidate=True, required_month=first)
        registry.require_active_service_editor(actor, sid)
        loaded = schedule_plan.excel_plan(registry, sid, year, number, events, discover_tasks=True)
        if not any(names for day in loaded["slots"].values() for names in day.values()):
            raise ValueError("На листе нет назначений.")
        changes = registry.excel_roster_changes(sid, loaded["new_tasks"], loaded["roster_assignments"])
        candidate = {**(stored or {}), **loaded, "service_id": sid, "month": month}
        candidate.setdefault("approved", None)
        days = schedule_plan.approved_slot_days(candidate, people)
        warnings = registry.task_assignment_warnings(
            sid, loaded["slots"], tasks=loaded["tasks"], complete=True, month=month,
            days=loaded["days"], approved_slot_days=days, excel_roster_changes=changes, reuse_approved=False)
        together = together_approval.check_plan(registry, candidate)
        preview = schedule_plan.visible_schedule(registry, {**loaded, "service_id": sid, "month": month},
                                                 notes_by_day=loaded["schedule_notes"])
        lines = schedule_plan.excel_preview_lines(preview, people, (settings["day_from"], settings["day_to"]))
        for key, label in (("missing_dates", "Нет дат"), ("unbound", "Без Telegram"), ("skipped", "Пропущены")):
            if loaded[key]:
                lines.append(label + " · " + ", ".join(loaded[key]))
        if changes:
            raise ValueError("Excel меняет состав команды. Сначала подтвердите изменения в «График → Yandex» в боте.")
        params = dict(dates=loaded["dates"], tasks=loaded["tasks"], slots=loaded["slots"], days=loaded["days"],
                      served_offsets=schedule_plan.served_offsets(candidate, people), approved_slot_days=days,
                      expected_version=registry.schedule_plan_version(stored),
                      expected_replacements=registry.schedule_replacement_version(sid),
                      acknowledged_warnings=warnings, excel_new_tasks=loaded["new_tasks"],
                      excel_roster_assignments=loaded["roster_assignments"], excel_schedule_notes=loaded["schedule_notes"],
                      expected_roster_changes=changes, expected_catalog=registry.list_service_tasks(sid),
                      expected_together=together.revisions)
        return plain_text("\n".join([*lines, *warnings, *together.warnings])), (params, source.get("digest"))
    manual = kind == "manual" and sid == "assembly" and not stored
    if not manual and kind != "calculate":
        raise ValueError("Действие недоступно.")
    run = current if current and current["status"] != "skipped" else schedule_plan.free_run(sid, year, number)
    if loader is not None:
        loader = partial(loader, refresh_reference_data=False)
    plan, summary = await schedule_plan.prepare_draft(registry, run, loader, LOG)
    text = schedule_plan.plan_text(service["name"], schedule_plan.visible_schedule(registry, plan), summary,
                                   tz, (settings["day_from"], settings["day_to"]))
    params = {k: plan[k] for k in ("run_id", "dates", "tasks", "slots", "last_served", "note", "days")}
    params.update(expected_updated_at=stored["updated_at"] if stored else None, expected_people=summary.people)
    if summary.together_checked:
        params["expected_together"] = summary.together_revision
    if manual:
        params.update(slots={day: {task["name"]: [] for task in plan["tasks"]} for day in plan["dates"]},
                      days={}, note=None)
        return "Пустой черновик на месяц", params
    return plain_text(text), params


def install(app, registry, bot, token, owner, tz):
    import secrets
    from time import monotonic
    from .report_server import telegram_actor

    loop = asyncio.get_running_loop()
    callback = registry.on_change
    worker = ServiceRegistry(registry.path, on_change=(lambda: loop.call_soon_threadsafe(callback)) if callback else None)
    slots = asyncio.Semaphore(3)
    pending = {}
    assets = Path(__file__).with_name("report_assets")

    async def asset(request):
        name = request.match_info["name"]
        if name == "app":
            name = "app.html"
        mime = {"html": "text/html", "css": "text/css", "js": "application/javascript"}
        return web.Response(body=(assets / name).read_bytes(), content_type=mime[name.split(".")[-1]], charset="utf-8")

    async def home(request):
        actor = telegram_actor(request.headers.get("X-Telegram-Init-Data"), token)
        if not actor:
            raise web.HTTPForbidden()
        try:
            async with slots:
                return web.json_response(await asyncio.to_thread(directory, worker, actor, owner, tz))
        except PermissionError:
            raise web.HTTPForbidden() from None

    async def handle(raw, args):
        actor, sid, month, data = args
        action = data["action"]
        try:
            async with slots:
                await asyncio.to_thread(worker.require_active_service_editor, actor, sid)
            async with slots, readiness.service_lock(sid):
                if action not in ("prepare", "commit"):
                    result = await asyncio.to_thread(configuration, worker, actor, sid, month, data)
                    # Disabling a task can also disable its group reminders.
                    if action == "group" or (action == "task" and data.get("enabled") is False):
                        context = getattr(registry, "web_context", None)
                        refresh = getattr(context, "refresh_service_reminder_jobs", None)
                        if callable(refresh):
                            await refresh()
                    return web.json_response(result)
                info = await asyncio.to_thread(configuration, worker, actor, sid, month, {"action": "info"})
                key = (actor, sid, month)
                if action == "prepare":
                    kind = data["kind"]
                    if kind in ("archive", "restore"):
                        archive_id = data["archive_id"] if kind == "restore" else None
                        if kind == "restore" and (type(archive_id) is not int or archive_id < 1):
                            raise ValueError("Выберите архивную версию.")
                        text, value = await asyncio.to_thread(
                            draft_archive.prepare, worker, actor, sid, month, archive_id,
                        )
                    else:
                        text, value = await prepare(registry, actor, sid, month, kind, tz)
                    fresh = await asyncio.to_thread(configuration, worker, actor, sid, month, {"action": "info"})
                    if fresh["version"] != info["version"]:
                        raise ValueError("Данные изменились во время проверки. Повторите предпросмотр.")
                    nonce = secrets.token_urlsafe(24)
                    for k in list(pending):
                        if pending[k][0] <= monotonic():
                            del pending[k]
                    if len(pending) >= 64:
                        pending.pop(next(iter(pending)))
                    pending[key] = monotonic() + 300, nonce, info["version"], kind, value
                    def expire():
                        if key in pending and pending[key][1] == nonce:
                            pending.pop(key)
                    loop.call_later(300, expire)
                    return web.json_response({"preview": text, "nonce": nonce})
                entry = pending.get(key)
                if not entry or entry[0] <= monotonic() or entry[1] != data.get("nonce") or entry[2] != info["version"]:
                    raise ValueError("Предпросмотр устарел. Повторите проверку.")
                _, _, _, kind, value = pending.pop(key)
                registry.require_active_service_editor(actor, sid)
                service = registry.get_service(sid)
                if kind in ("archive", "restore"):
                    await asyncio.to_thread(draft_archive.commit, worker, actor, sid, month, **value)
                elif kind == "launch":
                    if value <= datetime.now(tz):
                        raise ValueError("Срок опроса истёк.")
                    await readiness.launch_run(bot, registry, service, *map(int, month.split("-")), value,
                                               tz, LOG, TELEGRAM_TEXT_LIMIT, actor_id=actor)
                elif kind == "close":
                    await readiness.close_run(bot, registry, value, service, tz, owner, LOG, TELEGRAM_TEXT_LIMIT,
                                              getattr(registry.web_context, "load_upcoming_service_events", None))
                elif kind == "excel":
                    params, digest = value
                    candidate = getattr(registry.web_context, "schedule_candidate_version", None)
                    if candidate and candidate() != digest:
                        raise ValueError("Файл изменился. Откройте предпросмотр заново.")
                    registry.import_excel_plan(actor, sid, month, expected_editor_version=info["editor_version"], **params)
                else:
                    registry.save_schedule_draft(sid, month, actor_id=actor,
                                                 expected_editor_version=info["editor_version"], **value)
                return web.json_response({"saved": True})
        except PermissionError:
            return editor_bridge.error(403, "Нет доступа к служению.")
        except ValueError as exc:
            return editor_bridge.error(400, str(exc))
        except (KeyError, TypeError, IndexError, OverflowError):
            return editor_bridge.error(400, "Проверьте параметры.")
        except Exception as exc:
            LOG.error("Ошибка Mini App (%s)", type(exc).__name__)
            return editor_bridge.error(503, "Обновите страницу и проверьте результат перед повтором.")

    async def api(request):
        return await editor_bridge.checked_request(request, token, tz, handle)

    from .posters import web as poster_web
    worker.schedule_source_key = getattr(registry, "schedule_source_key", None)
    worker.max_client = getattr(registry, "max_client", None)
    publisher = poster_web.install(app, worker, bot, token)
    if publisher:
        registry.poster_publisher = publisher
        publisher.app_url = getattr(getattr(registry, "web_context", None), "mini_app_url", None)
    app.router.add_get(r"/reports/{name:app|nav\.js|nav\.css|poster\.css|poster\.js}", asset)
    app.router.add_post("/reports/directory", home)
    app.router.add_post("/reports/app-api", api)

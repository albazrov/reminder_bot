"""Предложенный график по итогам опроса готовности (этап 5.4–5.5).

По сроку опроса бот распределяет отметившихся (`readiness.summarize`)
с учётом прошлого месяца и сохраняет предложение в `schedule_plans`.
Админ служения правит его («✏️ Изменить»), пересчитывает и утверждает.
Для публикации в чат требуется отдельное подтверждение.

Слоты графика: дата (ISO) → задача → ключи людей (`readiness_people`).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections import Counter
from functools import wraps
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from io import BytesIO
from typing import TypeVar

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, InputMediaDocument, InputMediaPhoto, ReplyParameters

from .excel_parser import ServiceAssignment, ServiceEvent, _schedule_sheet_name
from .group_send import send_to_service_group
from . import task_rules
from .month_summary import month_end, month_key, month_title
from .personal_delivery import current_roster_account
from .presentation import (
    unambiguous_contacts,
    apply_replacements, display_name, person_label,
    replacements_for_assignments, task_assignment_names, task_emoji,
)
from .readiness import (
    DEFAULT_PLAN_TITLE,
    DEFAULT_PLAN_UPDATE_TITLE,
    Summary,
    month_sundays,
    local_text,
    month_of,
    option_key,
    outside_answer_text,
    outside_name,
    phrase,
    render_template,
    summarize,
)
from .service_registry import (
    MaxSchedulePublication, ScheduleDraftApproval, ServiceRegistry, StaleDraftRefresh, StaleTogetherConfirmation,
    plan_target_thread, schedule_publications,
)
from .services import (
    ScheduleColumn, normalized_name, split_day_key, task_day_key,
    sort_tasks_for_display,
)
from .ui import (
    italic, plain_text, render_screen_chunks, screen_text_chunks, send_telegram_screen, user_link,
)


# Сколько ждать график прошлого месяца (секунды).
LOADER_TIMEOUT = 30


class PublishedNotSaved(RuntimeError):
    """График ушёл в чат, но отметка об утверждении не сохранилась."""

    def __init__(self, message="", *, cleanup_pending=False):
        super().__init__(message)
        self.cleanup_pending = cleanup_pending


def _stale_with_pending_cleanup(stale: StaleDraftRefresh) -> StaleDraftRefresh:
    return StaleDraftRefresh(
        f"{stale}\n⚠️ Не удалось убрать части неутверждённого графика. Сообщите суперадмину."
    )


def revision(plan: dict) -> str:
    """Версия графика для кнопок: правка или пересчёт меняют её, и
    кнопки с прежней версией считаются устаревшими."""
    data = json.dumps(
        [plan["updated_at"], plan["run_id"], plan["slots"],
         plan.get("days", {}), plan.get("tasks", [])],
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha1(data.encode()).hexdigest()[:6]


def previous_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _short(day: str) -> str:
    return date.fromisoformat(day).strftime("%d.%m")


def served_dates(slots: dict) -> dict[str, list[str]]:
    """Ключ человека → даты, когда он стоит в графике (связка задач «в
    одну неделю» в дату — одна дата)."""
    result: dict[str, set[str]] = {}
    for day, tasks in slots.items():
        for people in tasks.values():
            for person in people:
                result.setdefault(person, set()).add(day)
    return {person: sorted(days) for person, days in result.items()}


async def last_served(
    registry, service_id: str, year: int, month: int, people: list[dict],
    events_loader, logger: logging.Logger,
) -> tuple[dict[str, str], str | None]:
    """Последнее служение каждого в месяце перед (year, month): по
    утверждённому графику бота, иначе по Excel. Второе — пометка, если
    прошлый месяц учесть не удалось."""
    py, pm = previous_month(year, month)
    previous = registry.get_schedule_plan(service_id, month_key(py, pm))
    if previous is not None and previous["approved"] is not None:
        # Фактический день служения — как был при публикации (разовый или
        # свой день), иначе воскресенье графика.
        served = previous.get("served_offsets") or {}
        snapshot = bool(previous.get("served_snapshot") or served)
        by_key = {person["key"]: person for person in people}
        approved_days = previous.get("approved_days") or {}

        def offset_of(person: str, day: str) -> int:
            if snapshot:
                return served.get(day, {}).get(person) or 0
            # Утверждён до снимка: разовый день на дату, иначе свой день.
            offset = approved_days.get(day, {}).get(person)
            if offset is None:
                offset = (by_key.get(person) or {}).get("day_offset")
            return offset or 0

        result = {}
        for person, days in served_dates(previous["approved"]).items():
            result[person] = max(
                date.fromisoformat(day) + timedelta(days=offset_of(person, day))
                for day in days
            ).isoformat()
        return result, None
    if events_loader is None:
        return {}, "прошлый месяц не учтён — график не загружен"
    first, last = date(py, pm, 1), month_end(py, pm)
    try:
        # Под service_lock: зависшая загрузка не должна держать служение.
        events = await asyncio.wait_for(
            events_loader(since=first, until=last, excel_only=True), LOADER_TIMEOUT
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "График прошлого месяца не загружен для интервалов", exc_info=True
        )
        return {}, "прошлый месяц не учтён — график не загрузился"
    # Имя в Excel → ключ; одинаковые имена у разных людей — неоднозначно.
    by_name: dict[str, list[str]] = {}
    for person in people:
        by_name.setdefault(normalized_name(person["name"]), []).append(
            person["key"]
        )
    result: dict[str, str] = {}
    for event in events:
        if event.service_id != service_id or not first <= event.event_date <= last:
            continue
        for assignment in event.assignments:
            if assignment.is_informational or not assignment.name:
                continue
            keys = by_name.get(normalized_name(assignment.name), [])
            if len(keys) != 1:
                continue
            day = event.event_date.isoformat()
            result[keys[0]] = max(result.get(keys[0], day), day)
    return result, None


def plan_tasks(registry, service_id: str, *, catalog: list[dict] | None = None) -> list[dict]:
    """Распределяемые задачи в порядке каталога: минимум и максимум
    (служение без задач — одна задача с его названием)."""
    return [
        {
            "name": task["name"], "needed": task["needed"], "max": task["max"],
            "implicit": task["implicit"], "day": task.get("day"),
            "difficulty": task.get("difficulty", 1),
            **task_rules.dependency_fields(task),
        }
        for task in (
            catalog if catalog is not None else registry.plan_tasks(service_id)
        )
    ]


def implicit_plan(plan: dict) -> bool:
    """График служения без задач: одна задача с названием служения —
    в тексте и правке люди сразу под датой."""
    return len(plan["tasks"]) == 1 and bool(plan["tasks"][0].get("implicit"))


def display_tasks(plan: dict) -> list[dict]:
    """Порядок строк; исходный список задач и индексы редактора неизменны."""
    return sort_tasks_for_display(
        plan["tasks"], plan["service_id"], name=lambda task: task["name"],
    )


def _schedule_labels(catalog: list[dict]) -> set[str]:
    return {
        normalized_name(name)
        for task in catalog if task["enabled"] and task.get("show_schedule_label")
        for name in (task["name"], *task["aliases"])
    }


def _show_task_label(plan: dict, task: str) -> bool:
    labels = plan.get("schedule_labels")
    # Raw plans are also used by the task editor and the Excel export.
    return len(plan["tasks"]) > 1 if labels is None else normalized_name(task) in labels


def disabled_schedule_tasks(catalog: list[dict]) -> set[str]:
    return {
        normalized_name(name)
        for task in catalog if not task["enabled"]
        for name in (task["name"], *task["aliases"])
    }


def _assembly_notes(rows) -> dict[str, list[tuple[str, str]]]:
    notes = {}
    for service_id, day, label, value in rows:
        if service_id == "assembly":
            notes.setdefault(day, []).append((label, value))
    return notes


def _saved_schedule_notes(registry, service_id, *, source_key=None, connection=None):
    if source_key is None:
        source_key = getattr(registry, "schedule_source_key", None)
    if service_id != "assembly" or not source_key:
        return {}
    return _assembly_notes(registry.get_schedule_notes(source_key, connection=connection))


def _note_lines(notes_by_day, day: str | None, *additional: str, emitted: set[str] | None = None) -> list[str]:
    notes = []
    dates = set(additional)
    if day is not None:
        dates.add(day)
    if emitted is not None:
        dates -= emitted
        emitted.update(dates)
    for key in sorted(dates):
        suffix = f" ({date.fromisoformat(key):%d.%m})" if additional else ""
        for label, value in (notes_by_day or {}).get(key, ()):
            label = " ".join(label.split()) + suffix
            value = " ".join((value or "").split())
            notes.append(f"* {label} — {value}" if value else f"* {label}")
    return [italic(", ".join(notes))] if notes else []


def _display_notes(registry, plan, notes, *, source_key=None, working=False):
    if plan["service_id"] != "assembly" or not (
        plan.get("programme_json") or working and plan.get("programme_draft_json")
    ):
        return notes
    from .assembly import programme_notes
    saved = json.loads(plan.get("programme_json") or "{}")
    source = source_key or getattr(registry, "schedule_source_key", None)
    days = saved.get("days", {}) if saved.get("source") == source else {}
    changes = json.loads(plan.get("programme_draft_json") or "{}") if working else {}
    shown = notes.copy()
    programme_notes(shown, {**days, **changes}, days, display=True)
    return shown


def visible_schedule(registry, plan: dict, *, connection=None, notes_by_day=None, inline_notes=True, working=False) -> dict:
    """Apply live display settings without changing saved assignments."""
    catalog = registry.list_service_tasks(plan["service_id"], connection=connection)
    hidden = disabled_schedule_tasks(catalog)
    result = {**plan, "schedule_labels": _schedule_labels(catalog)}
    if not inline_notes:
        result["schedule_notes"] = {}
    elif plan["service_id"] == "assembly":
        if notes_by_day is None:
            notes_by_day = _saved_schedule_notes(registry, plan["service_id"], connection=connection)
        result["schedule_notes"] = _display_notes(registry, plan, notes_by_day, working=working)
    if not hidden:
        return result

    def visible(task: str) -> bool:
        return normalized_name(task) not in hidden

    def filter_slots(slots: dict) -> dict:
        return {day: {task: names for task, names in tasks.items() if visible(task)}
                for day, tasks in slots.items()}

    def filter_days(days: dict) -> dict:
        return {day: {key: value for key, value in offsets.items()
                      if (task := split_day_key(key)[1]) is None or visible(task)}
                for day, offsets in days.items()}

    for field in ("tasks", "approved_tasks"):
        if plan.get(field) is not None:
            result[field] = [task for task in plan[field] if visible(task["name"])]
    for field in ("slots", "approved", "approved_slot_days", "approved_fixed_days"):
        if plan.get(field) is not None:
            result[field] = filter_slots(plan[field])
    for field in ("days", "approved_days"):
        if plan.get(field) is not None:
            result[field] = filter_days(plan[field])
    if baseline := plan.get("baseline"):
        result["baseline"] = {
            **baseline, "slots": filter_slots(baseline["slots"]), "days": filter_days(baseline["days"]),
        }
    return result


def free_run(service_id: str, year: int, month: int) -> dict:
    """Опрос-заглушка графика без опроса: все воскресенья месяца."""
    return {
        "id": None, "service_id": service_id,
        "month": month_key(year, month), "status": "free",
        "dates": [day.isoformat() for day in month_sundays(year, month)],
    }


def plan_run(plan: dict, run: dict | None) -> dict:
    """Опрос, по которому составлен график (без опроса — заглушка)."""
    if plan["run_id"] is None:
        year, month = map(int, plan["month"].split("-"))
        return {**free_run(plan["service_id"], year, month),
                "dates": list(plan["dates"])}
    return run


def plan_summary(registry, plan: dict, run: dict | None, *, draft: bool = True) -> Summary:
    """Состав и ответы для экранов графика; без опроса — все свободны."""
    summary = summarize(
        registry, plan_run(plan, run), with_plan=False,
        assume_free=plan["run_id"] is None,
    )
    from .member_together import saved_pair_notes
    summary.together_notes = saved_pair_notes(registry, plan, summary, draft=draft)
    summary.together_notes_checked = True
    return summary


async def prepare_draft(
    registry, run: dict, events_loader, logger: logging.Logger,
) -> tuple[dict, Summary]:
    """Рассчитать график и вернуть тот же снимок ответов для его отображения.

    run["id"] is None — режим без опроса, все участники свободны.
    """
    year, month = month_of(run)
    input_revision = registry.together_revision(run["service_id"], month_key(year, month))
    people = registry.readiness_people(run["service_id"])
    served, note = await last_served(
        registry, run["service_id"], year, month, people, events_loader,
        logger,
    )
    catalog = registry.plan_tasks(run["service_id"])
    settings = registry.get_readiness_settings(run["service_id"])
    summary = await asyncio.to_thread(
        summarize, registry, run,
        last_served={key: date.fromisoformat(day) for key, day in served.items()},
        assume_free=run["id"] is None,
        catalog=catalog, settings=settings,
        input_revision=input_revision, input_revision_checked=True,
    )
    if input_revision != registry.together_revision(run["service_id"], month_key(year, month)):
        raise StaleDraftRefresh("Входные данные связанного графика изменились во время расчёта.")
    if summary.together_notes:
        note = "\n".join(filter(None, [note, *summary.together_notes]))
    tasks = plan_tasks(registry, run["service_id"], catalog=catalog)
    for task in tasks:
        skipped = sorted(d.isoformat() for d, name in summary.plan_input.skipped if name == task["name"])
        if skipped:
            task["skip_dates"] = skipped
    default_day = settings["day_from"]
    range_option = next(
        (option for option in run.get("options", ()) if "window" in option), None
    )
    window = (
        tuple(range_option["window"]) if range_option is not None
        else (settings["day_from"], settings["day_to"])
        if run["id"] is None and len(tasks) == 1 and tasks[0]["day"] is None
        else (0, 0)
    )
    if window != (0, 0) and len(tasks) == 1:
        tasks = [{**tasks[0], "window": list(window)}]
        default_day = window[0]
    if default_day:
        tasks = [{**task, "default_day": default_day} for task in tasks]
    slots = {
        day: {
            task["name"]: list(
                summary.plan.slots.get((date.fromisoformat(day), task["name"]), [])
            )
            for task in tasks
        }
        for day in run["dates"]
    }
    days = {}
    for (week, task), assigned in summary.plan.slots.items():
        for person in assigned:
            actual = summary.plan.slot_dates.get((week, task, person), week)
            original = summary.plan_input.slot_dates.get((week, task, person), week)
            window = summary.plan_input.slot_windows.get((week, task, person))
            if actual != original or (window and (actual != window[0]
                    or (week, task, person) in summary.plan.together_slots)):
                days.setdefault(week.isoformat(), {})[task_day_key(person, task)] = (actual - week).days
    plan = {
        "service_id": run["service_id"], "month": month_key(year, month),
        "run_id": run["id"], "source": "poll",
        "dates": list(run["dates"]), "tasks": tasks, "slots": slots,
        "last_served": served, "note": note, "edited": 0,
        "approved": None, "approved_at": None, "approved_days": {},
        "approved_tasks": None, "days": days, "republish": 0,
        "dirty": True, "message_ids": [], "baseline": None,
        "chat_id": None, "message_id": None, "updated_at": None,
        "served_offsets": {}, "served_snapshot": False,
    }
    return plan, summary


async def build_draft(
    registry, run: dict, events_loader, logger: logging.Logger,
    *, save: bool = True, existing: dict | None = None,
    can_save: Callable[[], bool] | None = None,
    expected_updated_at: str | None = None,
    actor_id: int | None = None,
) -> dict:
    """Вернуть временный прогноз или сохранить черновик, если запрос ещё актуален."""
    plan, summary = await prepare_draft(registry, run, events_loader, logger)
    if not save:
        return plan
    if can_save is not None and not can_save():
        return plan
    fields = ("run_id", "dates", "tasks", "slots", "days", "last_served", "note")
    if existing is not None and all(
        plan[key] == (_roster_history(existing, summary.people) if key == "last_served" else existing[key])
        for key in fields
    ):
        current = registry.get_schedule_plan(plan["service_id"], plan["month"])
        if not current or current["updated_at"] != existing["updated_at"]:
            raise StaleDraftRefresh("График изменился во время расчёта.")
        return existing
    save_options = (
        {"expected_updated_at": expected_updated_at, "expected_people": summary.people}
        if can_save is not None else {}
    )
    if actor_id is not None:
        save_options["actor_id"] = actor_id
    if summary.together_checked:
        save_options["expected_together"] = summary.together_revision
    return registry.save_schedule_draft(
        plan["service_id"], plan["month"],
        run_id=plan["run_id"], dates=plan["dates"], tasks=plan["tasks"],
        slots=plan["slots"], last_served=plan["last_served"],
        note=plan["note"], days=plan["days"], **save_options,
    )


async def ensure_plan(
    registry, run: dict, events_loader, logger: logging.Logger,
) -> dict:
    """График закрытого опроса: сохранённый или (нет, опрос перезапущен)
    — новый предложенный."""
    plan = registry.get_schedule_plan(run["service_id"], month_key(*month_of(run)))
    if plan is not None and plan["run_id"] == run["id"]:
        return sync_implicit_task(registry, plan)
    return await build_draft(registry, run, events_loader, logger)


def sync_implicit_task(registry, plan: dict) -> dict:
    """Служение без задач переименовано в каталоге — задача графика
    (его название) переименовывается вслед, правки сохраняются."""
    current = registry.plan_tasks(plan["service_id"])
    if (
        len(current) == 1 and current[0]["implicit"]
        and len(plan["tasks"]) == 1
        and (
            plan["tasks"][0]["name"] != current[0]["name"]
            or not plan["tasks"][0].get("implicit")
        )
    ):
        return registry.rename_plan_task(
            plan["service_id"], plan["month"], plan["tasks"][0]["name"],
            current[0]["name"],
        )
    return plan


def _names(people: list[dict]) -> dict[str, str]:
    return {person["key"]: person["name"] for person in people}


def covered(plan: dict) -> tuple[int, int]:
    """(закрыто обязательных мест, всего обязательных)."""
    done = total = 0
    for day, tasks in plan["slots"].items():
        for task in plan["tasks"]:
            if day in task.get("skip_dates", ()):
                continue
            people = tasks.get(task["name"], [])
            done += min(len(people), task["needed"])
            total += task["needed"]
    return done, total


def gaps(plan: dict) -> list[str]:
    lines = []
    for day in plan["dates"]:
        for task in display_tasks(plan):
            if day in task.get("skip_dates", ()):
                continue
            count = len(plan["slots"].get(day, {}).get(task["name"], []))
            if count < task["needed"]:
                lines.append(
                    f"⚠️ {_short(day)} «{task['name']}»: "
                    + ("никого" if not count else f"{count} из {task['needed']}")
                )
    return lines


WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def _weekday_date(day: date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"


def schedule_date_label(start: date, end: date | None = None, *, sunday_only: bool = False) -> str:
    """One actual date or range, using the short form for Sunday-only schedules."""
    if end is not None and end != start:
        return f"{_weekday_date(start)} – {_weekday_date(end)}"
    return f"{start:%d.%m}" if sunday_only and start.weekday() == 6 else _weekday_date(start)


def _window_date(start: date, end: date | None = None) -> str:
    """A fixed date or the entire service window for a single flexible role."""
    label = f"{start:%d.%m} ({WEEKDAYS[start.weekday()]})"
    if end is not None:
        label += f" – {end:%d.%m} ({WEEKDAYS[end.weekday()]})"
    return label


def _cleaning_date(start: date, end: date | None = None) -> str:
    months = ("янв.", "февр.", "мар.", "апр.", "мая", "июня", "июля",
              "авг.", "сент.", "окт.", "нояб.", "дек.")
    first = f"{start.day} {months[start.month - 1]}"
    if end is None or end == start:
        return first
    if start.month == end.month and start.year == end.year:
        return f"{start.day}–{end.day} {months[end.month - 1]}"
    return f"{first} – {end.day} {months[end.month - 1]}"


def day_label(day: str, window: tuple[int, int] = (0, 0)) -> str:
    """Дата графика; с окном дней служения — «01.11 (сб 31.10 – пн 02.11)»."""
    sunday = date.fromisoformat(day)
    start, end = window
    if (start, end) == (0, 0):
        return _short(day)
    return (
        f"{_short(day)} ({_weekday_date(sunday + timedelta(days=start))} – "
        f"{_weekday_date(sunday + timedelta(days=end))})"
    )


def day_offset(plan: dict | None, person: dict | None, day: str) -> int | None:
    """День человека на дату: разовый в графике, иначе личный."""
    key = (person or {}).get("key")
    override = (plan or {}).get("days", {}).get(day, {}).get(key)
    if override is not None:
        return override
    return (person or {}).get("day_offset")


def task_days(plan: dict) -> dict[str, int]:
    """Свои дни задач графика (спевка — вс −4)."""
    return {
        task["name"]: task["day"] for task in plan["tasks"]
        if task.get("day") is not None
    }


def specified_slot_offset(plan: dict, person: dict | None, day: str,
                          task: str) -> int | None:
    """Explicit assignment, task or personal day, without a window fallback."""
    key = (person or {}).get("key")
    overrides = plan.get("days", {}).get(day, {})
    task_key = task_day_key(str(key), task)
    if task_key in overrides:
        # None отменяет общий разовый день только для этой задачи.
        override = overrides[task_key]
    else:
        override = overrides.get(key)
    if override is not None:
        return override
    own = task_days(plan).get(task)
    if own is not None:
        return own
    personal = (person or {}).get("day_offset")
    if personal is not None:
        return personal
    return None


def slot_offset(plan: dict, person: dict | None, day: str,
                task: str) -> int | None:
    """День человека: заданный день или начало окна служения."""
    explicit = specified_slot_offset(plan, person, day, task)
    if explicit is not None:
        return explicit
    return next(
        (
            item.get("default_day") for item in plan["tasks"]
            if item["name"] == task
        ),
        None,
    )


def period_label(sunday: date, spans: set[tuple[date, date]]) -> tuple[str, str]:
    """Тип и подпись периода выбора по фактическим срокам задач."""
    if len(spans) == 1:
        start, end = next(iter(spans))
        if start == end:
            return "date", f"{start:%d.%m}"
        return "range", f"{start:%d.%m}–{end:%d.%m}"
    monday = sunday - timedelta(days=sunday.weekday())
    end = max([sunday, *(end for _, end in spans)])
    return "week", f"{sunday.isocalendar().week} нед. {monday:%d.%m}–{end:%d.%m}"


def plan_period(plan: dict, day: str, people: dict) -> tuple[str, str]:
    sunday = date.fromisoformat(day)
    spans = set()
    for task in plan["tasks"]:
        name = task["name"]
        for key in slot_people(plan, day, name) or [None]:
            offset = specified_slot_offset(plan, people.get(key) or {"key": key}, day, name)
            if offset is None:
                default = task.get("default_day") or 0
                start, end = task.get("window") or (default, default)
            else:
                start = end = offset
            spans.add((sunday + timedelta(days=start), sunday + timedelta(days=end)))
    return period_label(sunday, spans or {(sunday, sunday)})


def _selected_slot(summary: Summary, key: str, day: str, task: str,
                   service_day: date) -> bool:
    available = summary.available.get(key, ())
    return (
        option_key(service_day.isoformat(), task) in available
        or service_day.isoformat() in available
        or ((day, task) in summary.range_slots and day in available)
        or (not summary.date_options and day in available)
    )


def served_offsets(plan: dict, people: list[dict]) -> dict:
    """Фактический сдвиг дня служения каждого поставленного (разовый, день
    задачи или свой день) — снимок при публикации. У человека в нескольких
    задачах даты — самый поздний день."""
    by_key = {person["key"]: person for person in people}
    latest: dict[tuple[str, str], int] = {}
    for day, tasks in plan["slots"].items():
        for task, keys in tasks.items():
            for key in keys:
                offset = slot_offset(
                    plan, by_key.get(key) or {"key": key}, day, task
                ) or 0
                latest[day, key] = max(offset, latest.get((day, key), offset))
    result: dict = {}
    for (day, key), offset in latest.items():
        if offset:
            result.setdefault(day, {})[key] = offset
    return result


def approved_slot_days(plan: dict, people: list[dict]) -> dict:
    """Resolved assignment offsets, frozen with the published schedule."""
    by_key = {person["key"]: person for person in people}
    return {
        day: {
            task: {
                key: slot_offset(
                    plan, by_key.get(key) or {"key": key}, day, task
                ) or 0
                for key in keys
            }
            for task, keys in tasks.items()
        }
        for day, tasks in plan["slots"].items()
    }


def approved_fixed_days(plan: dict, people: list[dict]) -> dict:
    by_key = {person["key"]: person for person in people}
    result: dict = {}
    for day, tasks in plan["slots"].items():
        for task, keys in tasks.items():
            for key in keys:
                offset = specified_slot_offset(
                    plan, by_key.get(key) or {"key": key}, day, task,
                )
                if offset is not None:
                    result.setdefault(day, {}).setdefault(task, {})[key] = offset
    return result


def served_days(plan: dict, people: list[dict]) -> dict[str, set[date]]:
    """Фактические дни задач, с учётом дня задачи и личных переносов."""
    by_key = {person["key"]: person for person in people}
    result: dict[str, set[date]] = {}
    for day, tasks in plan["slots"].items():
        sunday = date.fromisoformat(day)
        for task, keys in tasks.items():
            for key in keys:
                offset = slot_offset(
                    plan, by_key.get(key) or {"key": key}, day, task
                ) or 0
                result.setdefault(key, set()).add(
                    sunday + timedelta(days=offset)
                )
    return result


def workload_lines(
    load: dict[str, set[date]], people: list[dict], previous: dict[str, str],
) -> list[str]:
    by_key = {
        person["key"]: person for person in people
        if person.get("tasks") or person["key"] in load
    }
    for key in load:
        name = assignment_name(key)
        by_key.setdefault(key, {"key": key, "name": name, "telegram_id": None})
    ordered = sorted(
        by_key.values(),
        key=lambda person: (-len(load.get(person["key"], ())), person["name"]),
    )
    lines = ["", "👥 Нагрузка (дней служения в месяце):"]
    names = [display_name(person) for person in ordered]
    for person in ordered:
        key = person["key"]
        label = display_name(person)
        if names.count(label) > 1 and person.get("username"):
            label += f" (@{person['username'].lstrip('@')})"
        days = sorted(load.get(key, ()))
        last = date.fromisoformat(previous[key]) if previous.get(key) else None
        intervals = []
        for day in days:
            intervals.append(
                f"{(day - last).days / 7:.1f}".rstrip("0").rstrip(".")
                if last is not None and last < day
                else "нет данных"
            )
            last = day
        lines.append(
            f"   {len(days)} — {label}"
            + ("" if person["telegram_id"] else " (без Telegram)")
            + (" · интервалы, нед.: " + ", ".join(intervals) if days else "")
        )
    lines.append(
        "Интервалы: от прошлого известного служения к первому назначению, "
        "затем между назначениями по порядку. «Нет данных» — история неизвестна."
    )
    return lines


def schedule_week_label(sunday: date, last: date) -> str:
    """Include the end of a service window extending past Sunday."""
    return f"Неделя {sunday - timedelta(days=6):%d.%m}–{max(sunday, last):%d.%m}"


def week_groups(plan: dict, day: str, window: tuple[int, int], by_key: dict | None = None
                ) -> tuple[str, list[tuple[str, int | None, list[dict]]]]:
    """График по неделям (у задач свои дни): «Неделя 26.10–01.11» и дни
    недели по порядку, у каждого — его задачи. Правая граница включает
    персональные переносы после воскресенья. Элемент:
    подпись дня, сдвиг дня (None — окно служения), задачи."""
    sunday = date.fromisoformat(day)
    own = task_days(plan)
    groups: dict[int | None, list[dict]] = {}
    base = None if window != (0, 0) else 0
    for task in display_tasks(plan):
        groups.setdefault(
            own.get(task["name"], task.get("default_day", base)),
            [],
        ).append(task)
    offsets = [offset for offset in groups if offset is not None]
    by_key = by_key or {}
    for task, keys in plan.get("slots", {}).get(day, {}).items():
        for key in keys:
            offsets.append(slot_offset(plan, by_key.get(key) or {"key": key}, day, task) or 0)
    last = max([window[1] if None in groups else 0, *offsets])
    title = schedule_week_label(sunday, sunday + timedelta(days=last))
    result = []
    # Окно служения — после задач со своим днём в тот же день.
    for offset in sorted(
        groups,
        key=lambda value: (window[0], 1) if value is None else (value, 0),
    ):
        if offset is None:
            label = (
                f"{_weekday_date(sunday + timedelta(days=window[0]))} – "
                f"{_weekday_date(sunday + timedelta(days=window[1]))}"
            )
        else:
            label = _weekday_date(sunday + timedelta(days=offset))
        result.append((label, offset, groups[offset]))
    return title, result


def week_events(events: list, own_days: dict[str, int]) -> list[dict]:
    """События графика Excel по воскресеньям: задача со своим днём (спевка
    — вс −4, в файле — отдельной средой) — в блоке своего воскресенья.
    Элемент: дата (воскресенье), назначения и фактический день задач,
    отличный от даты."""
    blocks: dict[date, dict] = {}
    for event in sorted(events, key=lambda item: item.event_date):
        if not event.assignments:
            # Дата без назначений — тоже в обзоре.
            blocks.setdefault(
                event.event_date,
                {"date": event.event_date, "assignments": [], "days": {},
                 "moments": []},
            )
        for assignment in event.assignments:
            offset = own_days.get(assignment.task)
            sunday = event.event_date
            if offset is not None and event.event_date.weekday() != 6:
                candidate = event.event_date - timedelta(days=offset)
                if candidate.weekday() == 6:
                    sunday = candidate
            block = blocks.setdefault(
                sunday,
                {"date": sunday, "assignments": [], "days": {}, "moments": []},
            )
            block["assignments"].append(assignment)
            # Дата каждого назначения — как в файле.
            block["moments"].append(event.event_date)
            if event.event_date != sunday:
                block["days"][assignment.task] = event.event_date
    return [blocks[day] for day in sorted(blocks)]


def week_person_day(plan: dict, person: dict | None, day: str, task: str,
                    group_offset: int | None) -> str:
    """День человека в графике по неделям — в скобках, только если он не
    совпадает с днём строки."""
    offset = slot_offset(plan, person, day, task)
    if offset is None or offset == group_offset:
        return ""
    return (
        " (" + _weekday_date(date.fromisoformat(day) + timedelta(days=offset))
        + ")"
    )


def person_day(person: dict | None, day: str, plan: dict | None = None,
               task: str | None = None) -> str:
    """« (чт 29.10)» для человека с личным (или разовым) днём служения —
    в скобках, как окно у даты."""
    offset = (
        slot_offset(plan, person, day, task)
        if plan is not None and task is not None
        else day_offset(plan, person, day)
    )
    if offset is None:
        return ""
    return (
        " (" + _weekday_date(date.fromisoformat(day) + timedelta(days=offset))
        + ")"
    )


def _sunday_only(plan: dict, by_key: dict, day: str, window: tuple[int, int]) -> bool:
    """A Sunday-only schedule needs a date heading even with explicit zero offsets."""
    if window != (0, 0) or date.fromisoformat(day).weekday() != 6:
        return False
    own = task_days(plan)
    return (
        all(own.get(task["name"], task.get("default_day")) in (None, 0) for task in plan["tasks"])
        and all(
            slot_offset(plan, by_key.get(key) or {"key": key}, day, task) in (None, 0)
            for task, keys in plan["slots"].get(day, {}).items() for key in keys
        )
    )


def date_header(plan: dict, by_key: dict, day: str,
                window: tuple[int, int]) -> tuple[str, bool]:
    """Заголовок даты и скрывать ли дни у людей. Для общего воскресенья
    показывается одна дата. У всех поставленных один и тот же свой день — он в скобках у даты («29.11 (чт 26.11)»), у имён
    не повторяется; у всех свои, но разные — дата без периода; иначе —
    дата с окном служения."""
    if _sunday_only(plan, by_key, day, window):
        return schedule_date_label(date.fromisoformat(day), sunday_only=True), True
    offsets = {
        slot_offset(plan, by_key.get(key) or {"key": key}, day, task)
        for task, keys in plan["slots"].get(day, {}).items() for key in keys
    }
    if offsets and None not in offsets and len(offsets) == 1:
        (offset,) = offsets
        moment = date.fromisoformat(day) + timedelta(days=offset)
        return f"{_short(day)} ({_weekday_date(moment)})", True
    if offsets and None not in offsets:
        return _short(day), False
    return day_label(day, window), False


def window_of(registry, service_id: str) -> tuple[int, int]:
    settings = registry.get_readiness_settings(service_id)
    return settings["day_from"], settings["day_to"]


def schedule_task_lines(task: str, names: list[str], *, show_label: bool,
                        indent: str = "  ", empty: str = "—",
                        needed: int | None = None) -> list[str]:
    """Format prepared labels, preserving mentions, marks and removal numbers."""
    heading = f"{indent}{task_emoji(task)} {task}" if show_label else ""
    if not names:
        return [f"{heading}: {empty}" if heading else f"{indent}{empty}"]
    shortage = f"⚠️ {len(names)} из {needed}" if needed and len(names) < needed else ""
    lines = []
    if heading:
        lines.append(heading + (f" · {shortage}" if shortage else ""))
    bullet_indent = indent + "  " if heading else indent
    lines.extend(f"{bullet_indent}• {name}" for name in names)
    if shortage and not heading:
        lines.append(f"{indent}{shortage}")
    return lines


def _cleaning_day_blocks(plan: dict, day: str, by_key: dict, assignment_label,
                         empty: str, *, show_shortage: bool) -> Iterator[tuple[date, list[str]]]:
    task = plan["tasks"][0]
    sunday = date.fromisoformat(day)
    window = task.get("window")
    start, end = window or (0, 0)
    keys = plan["slots"].get(day, {}).get(task["name"], [])
    groups: dict[int | None, list[str]] = {}
    for key in keys:
        person = by_key.get(key) or {"key": key}
        offset = (
            specified_slot_offset(plan, person, day, task["name"]) if window
            else slot_offset(plan, person, day, task["name"]) or 0
        )
        groups.setdefault(offset, []).append(key)
    if not groups:
        groups[None if window else 0] = []
    ordered = sorted(groups, key=lambda offset: start if offset is None else offset)
    for offset in ordered:
        label = (
            _cleaning_date(sunday + timedelta(days=start), sunday + timedelta(days=end))
            if offset is None else _cleaning_date(sunday + timedelta(days=offset))
        )
        if not window and offset == 0:
            label = _short(day)
        lines = [f"🗓 {label}", *schedule_task_lines(
            task["name"], [assignment_label(key, task["name"]) for key in groups[offset]],
            show_label=_show_task_label(plan, task["name"]), empty=empty,
        )]
        # The minimum applies to the whole week, not to each personal date.
        if show_shortage and offset == ordered[-1] and 0 < len(keys) < task["needed"]:
            lines.append(f"  ⚠️ {len(keys)} из {task['needed']}")
        yield sunday + timedelta(days=start if offset is None else offset), lines


def _range_dates(sunday: date, task: dict, offsets) -> tuple[date, ...]:
    """A flexible or vacant slot is displayed at the start of its range."""
    start = sunday + timedelta(days=task["window"][0])
    return tuple(start if offset is None else sunday + timedelta(days=offset) for offset in offsets) or (start,)


def plan_day_lines(plan: dict, day: str, by_key: dict, names: dict,
                   window: tuple[int, int], mark, *,
                   empty: str = "—", show_shortage: bool = True,
                   emitted_note_days: set[str] | None = None,
                   numbered_assignments: list[tuple[str, str]] | None = None) -> list[str]:
    if emitted_note_days is None:
        emitted_note_days = set()

    def group_notes(tasks, anchor, reserved=(), *, include_sunday=False):
        notes = plan.get("schedule_notes")
        if not notes:
            return []
        other_days = {
            moment.isoformat() for task in tasks
            for moment, _ in task_moments(plan, by_key, day, task["name"])
            if moment.isoformat() != anchor and moment.isoformat() not in reserved
        }
        if include_sunday:
            other_days.add(day)
        return _note_lines(notes, anchor, *other_days, emitted=emitted_note_days)

    def assignment_label(key: str, task: str) -> str:
        label = names.get(key, assignment_name(key)) + mark(key, day, task)
        if numbered_assignments is not None:
            # Number after grouping by day, in the order shown to the editor.
            numbered_assignments.append((task, key))
            return f"{len(numbered_assignments)}. {label}"
        return label

    if len(plan["tasks"]) == 1 and day in plan["tasks"][0].get("skip_dates", ()):
        name = plan["tasks"][0]["name"]
        return [f"🗓 {_short(day)}",
                *schedule_task_lines(name, [], show_label=_show_task_label(plan, name), empty="Нет"),
                *_note_lines(plan.get("schedule_notes"), day, emitted=emitted_note_days)]
    if len(plan["tasks"]) == 1 and plan.get("service_id") == "office_cleaning":
        return [
            line for _, block in _cleaning_day_blocks(
                plan, day, by_key, assignment_label, empty, show_shortage=show_shortage,
            )
            for line in block
        ]
    if len(plan["tasks"]) == 1 and "window" in plan["tasks"][0]:
        task = plan["tasks"][0]
        keys = plan["slots"].get(day, {}).get(task["name"], [])
        start, end = task["window"]
        sunday = date.fromisoformat(day)

        interval = _window_date(sunday + timedelta(days=start), sunday + timedelta(days=end))
        offsets = {
            key: specified_slot_offset(plan, by_key.get(key) or {"key": key}, day, task["name"])
            for key in keys
        }

        def label(key: str) -> str:
            offset = offsets[key]
            return interval if offset is None else _window_date(
                sunday + timedelta(days=offset)
            )

        header = label(keys[0]) if len(keys) == 1 else (
            f"К воскресенью {sunday:%d.%m}" if keys else interval
        )
        names_with_days = [
            assignment_label(key, task["name"])
            + (f" — {label(key)}" if len(keys) > 1 else "")
            for key in keys
        ]
        note_days = {moment.isoformat() for moment in _range_dates(sunday, task, offsets.values())}
        return [f"🗓 {header}", *schedule_task_lines(
            task["name"], names_with_days, show_label=_show_task_label(plan, task["name"]),
            empty=empty, needed=task["needed"] if show_shortage else None,
        ), *_note_lines(plan.get("schedule_notes"), day, *(note_days - {day}), emitted=emitted_note_days)]
    weekly = bool(task_days(plan)) or any(
        task.get("default_day") is not None for task in plan["tasks"]
    )
    if weekly and not _sunday_only(plan, by_key, day, window):
        title, groups = week_groups(plan, day, window, by_key)
        shared_day = False
    else:
        title, shared_day = date_header(plan, by_key, day, window)
        groups = [("", None, display_tasks(plan))]
    lines = [f"🗓 {title}"]
    anchors = {
        (date.fromisoformat(day) + timedelta(days=offset or 0)).isoformat()
        for _, offset, _ in groups
    } if plan.get("schedule_notes") else set()
    for index, (label, offset, tasks) in enumerate(groups):
        if label:
            lines.append(f"  {label}")
        for task in tasks:
            name = task["name"]
            if day in task.get("skip_dates", ()):
                lines += schedule_task_lines(
                    name, [], show_label=_show_task_label(plan, name),
                    indent="    " if label else "  ", empty="Нет",
                )
                continue
            people = []
            for key in plan["slots"].get(day, {}).get(name, []):
                person = by_key.get(key) or {"key": key}
                shown = assignment_label(key, name)
                if label:
                    shown += week_person_day(plan, person, day, name, offset)
                elif not shared_day:
                    shown += person_day(person, day, plan, name)
                people.append(shown)
            lines += schedule_task_lines(
                name, people, show_label=_show_task_label(plan, name),
                indent="    " if label else "  ", empty=empty,
                needed=task.get("needed") if show_shortage else None,
            )
        if plan.get("schedule_notes"):
            # Reserve the Sunday for its explicit group, keeping all actual dates in the window.
            shared = offset is None and any(item[1] == 0 for item in groups)
            anchor = None if shared else (date.fromisoformat(day) + timedelta(days=offset or 0)).isoformat()
            lines += group_notes(
                tasks, anchor, anchors, include_sunday=index == 0 and day not in anchors,
            )
    return lines


def plan_person_mark(plan: dict, summary: Summary, by_key: dict,
                     person: str, day: str, task: str) -> str:
    if person in {item["key"] for item in summary.not_answered}:
        return "*"
    service_day = date.fromisoformat(day) + timedelta(
        days=slot_offset(plan, by_key.get(person), day, task) or 0
    )
    if (
        plan["run_id"] is not None and person in summary.answered
        and not _selected_slot(summary, person, day, task, service_day)
    ):
        return "°"
    return ""


def _roster_history(plan, people):
    """Resolve parked dates only for matching accounts, including after approval."""
    history = plan.get("last_served") or {}
    if not any(_FORMER_SUFFIX in key for key in history):
        return history
    result = dict(history)
    for person in people:
        if person.get("in_roster") and person.get("telegram_id"):
            for account in (person["telegram_id"], *person.get("previous_telegram_ids", ())):
                parked = _unlinked_one_off(dict(person, telegram_id=account))
                if parked in result:
                    date_value = result.pop(parked)
                    key = person["key"]
                    result[key] = max(result.get(key, ""), date_value)
    return result


def draft_display(plan: dict, people: list[dict]) -> dict:
    """Resolve saved owners for display only. Editing still uses the stored keys and revision."""
    if plan.get("editor_draft"):
        from .schedule_editor import _draft_view
        plan = _draft_view(plan, people)
    history = _roster_history(plan, people)
    if history and history is not plan.get("last_served"):
        return {**plan, "last_served": history}
    return plan


def plan_text(service_label: str, plan: dict, summary: Summary, tz,
              window: tuple[int, int] = (0, 0), *,
              status_override: str | None = None, empty: str = "—") -> str:
    """window — окно дней служения от воскресенья (Уборка: −1, +1)."""
    plan = draft_display(plan, summary.people)
    year, month = map(int, plan["month"].split("-"))
    names = {person["key"]: display_name(person) for person in summary.people}
    by_key = {person["key"]: person for person in summary.people}
    silent = {person["key"] for person in summary.not_answered}
    polled = [person for person in summary.people if person["tasks"]]
    used_unpicked = False

    def mark(person: str, day: str, task: str) -> str:
        """* — не ответил; ° — ответил, но эту дату не отмечал (решение 16:
        его даты заняли другие — вместо не ответившего; или вручную)."""
        nonlocal used_unpicked
        result = plan_person_mark(plan, summary, by_key, person, day, task)
        if result == "°":
            used_unpicked = True
        return result

    done, total = covered(plan)
    source_mode = plan_source_mode(plan)
    if plan["approved"] is None:
        status = "📝 Черновик — ещё не утверждён"
    elif plan.get("draft_changed", plan["dirty"]):
        status = "✏️ Есть правки после утверждения. Отправка в чат — отдельным шагом."
    elif plan.get("moved"):
        status = "📍 Сменился чат или тема служения. Для публикации нажмите «📤 Отправить»."
    elif plan.get("publication_stale"):
        status = "✅ График утверждён. В Telegram осталась предыдущая версия."
    else:
        status = f"✅ Утверждён {local_text(plan['approved_at'], tz)}"
    if status_override is not None:
        status = status_override
    source_label = {
        "poll": "Опрос", "auto": "Авто", "excel": "Excel",
    }[source_mode]
    if source_mode == "excel":
        overview = "📥 Источник — Excel, напоминания и замены по графику бота"
    elif source_mode == "auto":
        overview = "🧮 Без опроса: все из состава считаются свободными"
    else:
        overview = f"Ответили {len(summary.answered)} из {len(polled)}"
    lines = [
        f"📋 {service_label} › График › {source_label} › {month_title(year, month)}",
        status,
        "",
        overview + f" · закрыто мест {done} из {total}",
    ]
    if summary.together_notes:
        lines += ["", *summary.together_notes]
    used_silent = False
    emitted_note_days = set()
    for day in plan["dates"]:
        used_silent |= any(
            person in silent for people in plan["slots"].get(day, {}).values()
            for person in people
        )
        lines += ["", *plan_day_lines(
            plan, day, by_key, names, window, mark, empty=empty, emitted_note_days=emitted_note_days,
        )]
    # Нагрузка — фактические дни служения, а не недели графика.
    load = served_days(plan, summary.people)
    lines += workload_lines(load, summary.people, plan.get("last_served") or {})
    problems = gaps(plan)
    if problems:
        lines += [""] + problems
    if plan.get("approval_warnings") and plan["approved"] is not None:
        lines += ["", "⚠️ При утверждении приняты предупреждения:"] + plan["approval_warnings"]
    # Задача без людей во все даты, хотя её выполняют люди состава, —
    # обычно её включили после составления черновика.
    able = {task for person in summary.people for task in person["tasks"]}
    idle = [
        task["name"] for task in display_tasks(plan)
        if task["name"] in able and not any(
            plan["slots"].get(day, {}).get(task["name"]) for day in plan["dates"]
        )
    ]
    if idle and plan["approved"] is None and not implicit_plan(plan):
        lines.append(
            "ℹ️ Никого во все даты: " + ", ".join(f"«{name}»" for name in idle)
            + ". Если задачу включили после составления — «🔄 Пересчитать»."
        )
    if used_silent:
        lines.append(
            "* не ответил(а) — поставлен(а) по общей логике, после ответивших"
        )
    if used_unpicked:
        lines.append(
            "° не отмечал(а) эту дату в опросе — отмеченные заняли другие "
            "(поставлен(а) вместо не ответившего) или поставлен(а) вручную"
        )
    for answer in summary.outside:
        days = outside_answer_text(answer["dates"], summary.reverse_poll)
        lines.append(
            f"⚪ Вне состава отметились: {outside_name(answer)} ({days}) — "
            "нет задач"
        )
    if plan.get("note"):
        stored = [line for line in plan["note"].splitlines()
                  if line.startswith("ℹ️ Совместное назначение не подтверждено:")]
        if not summary.together_notes_checked:
            lines += [line for line in stored if line not in summary.together_notes]
        note = "\n".join(line for line in plan["note"].splitlines() if line not in stored)
        if note:
            lines.append(f"ℹ️ Интервалы: {note}")
    return "\n".join(lines)


def plan_source_mode(plan: dict) -> str:
    """Источник плана: Excel имеет приоритет, иначе различаем опрос и авто."""
    if plan.get("source") == "excel":
        return "excel"
    return "auto" if plan.get("run_id") is None else "poll"


def slot_people(plan: dict, day: str, task: str) -> list[str]:
    return list(plan["slots"].get(day, {}).get(task, []))


def busy_on(plan: dict, day: str, task: str,
            bundles: dict | None = None) -> dict[str, str]:
    """Кто уже стоит в этот день на другой задаче: ключ → задача. Задача
    из его связки «в одну неделю» с этой — не занятость."""
    return {
        person: other
        for other, people in plan["slots"].get(day, {}).items()
        if other != task
        for person in people
        if not {task, other} <= (bundles or {}).get(person, frozenset())
        and not task_rules.compatible(plan["tasks"], task, other)
    }


def candidates(
    plan: dict, summary: Summary, day: str, task: str, *, shown: dict | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Кого можно поставить: (свободны и приписаны к задаче, не отвечали,
    остальные из состава). Уже стоящие в этот день — не предлагаются."""
    taken = set(slot_people(plan, day, task)) | set(
        busy_on(plan, day, task, summary.bundles)
    )
    if shown is None:
        shown = draft_display(plan, summary.people)
    if shown is not plan:
        # A namesake can change the roster key of a person already assigned.
        taken.update(slot_people(shown, day, task))
        taken.update(busy_on(shown, day, task, summary.bundles))
    silent = {person["key"] for person in summary.not_answered}
    free, quiet, rest = [], [], []
    anchors = task_rules.dependent_tasks(plan["tasks"]).get(task)
    mode = task_rules.dependency_modes(plan["tasks"]).get(task)
    team = {
        key for anchor in anchors or () for key in slot_people(shown, day, anchor)
    }
    for person in summary.people:
        key = person["key"]
        if key in taken or not person["tasks"]:
            continue
        if anchors and (task not in person["tasks"] or (
            mode == "required" and key not in team
        )):
            continue
        if key in silent:
            (quiet if task in person["tasks"] else rest).append(key)
        else:
            service_day = date.fromisoformat(day) + timedelta(
                days=slot_offset(shown, person, day, task) or 0
            )
            if task in person["tasks"] and _selected_slot(
                summary, key, day, task, service_day
            ):
                free.append(key)
            else:
                rest.append(key)
    if mode == "preferred":
        for group in (free, quiet, rest):
            group.sort(key=lambda key: key not in team)
    return free, quiet, rest


def choice_notes(plan: dict, summary: Summary, key: str, day: str,
                 task: str) -> list[str]:
    """Предупреждения, когда админ ставит человека вручную."""
    plan = draft_display(plan, summary.people)
    person = next(
        (item for item in summary.people if item["key"] == key), None
    )
    notes = []
    silent = {item["key"] for item in summary.not_answered}
    event_date = date.fromisoformat(day)
    service_day = event_date + timedelta(
        days=slot_offset(plan, person, day, task) or 0
    )
    if key in silent:
        notes.append("⚪ не отвечал(а) на опрос")
    elif not _selected_slot(summary, key, day, task, service_day):
        notes.append(f"⚠️ не отметил(а) {service_day:%d.%m}")
    if person is not None and task not in person["tasks"]:
        notes.append(f"⚠️ не приписан(а) к «{task}»")
    anchors = task_rules.dependent_tasks(plan["tasks"]).get(task)
    if anchors and task not in task_rules.dependency_modes(plan["tasks"]) and not any(
        key in slot_people(plan, day, anchor) for anchor in anchors
    ):
        notes.append("⚠️ ответственный не входит в смену; "
                     "при утверждении потребуется подтверждение")
    near = [
        other for other in sorted(served_days(plan, summary.people).get(key, ()))
        if other != service_day
        and abs((other - service_day).days) <= 7
    ]
    previous = plan["last_served"].get(key)
    if previous and (service_day - date.fromisoformat(previous)).days <= 7:
        near.append(date.fromisoformat(previous))
    for other in sorted(near):
        verb = "служил(а)" if other < service_day else "служит"
        notes.append(f"ℹ️ {verb} {other:%d.%m}")
    return notes


def plan_changes(old: dict, new: dict, names: dict[str, str],
                 nobody: str = "никого",
                 show: Callable[[str], str] | None = None,
                 *, service_id: str | None = None) -> list[str]:
    """Отличия нового графика от опубликованного — для «обновлён»: кто
    кого заменил («• 08.11 Денис → Филипп»; при нескольких задачах — с
    задачей), кто добавлен или убран. «Никого» означает пустую смену.
    Имена без склонения. show — как показать
    человека (упоминание), по умолчанию имя.
    Единственная задача сменила название (служение без задач переименовано
    в каталоге) — одной строкой, люди сравниваются под новым названием.
    При нескольких задачах смена набора — это выключение и включение, не
    переименование."""
    lines = []
    old_tasks = {task for tasks in old.values() for task in tasks}
    new_tasks = {task for tasks in new.values() for task in tasks}
    several = len(old_tasks | new_tasks) > 1
    if show is None:
        def show(key: str) -> str:
            return names.get(key, assignment_name(key))
    if len(old_tasks) == len(new_tasks) == 1 and old_tasks != new_tasks:
        (was,), (now,) = old_tasks, new_tasks
        several = False
        lines.append(f"• Задача «{was}» теперь называется «{now}»")
        old = {
            day: {(now if task == was else task): people
                  for task, people in tasks.items()}
            for day, tasks in old.items()
        }

    def difference(values, others):
        counts = Counter(values) - Counter(others)
        for key in values:
            if counts[key]:
                counts[key] -= 1
                yield key

    for day in sorted(set(old) | set(new)):
        tasks = list(dict.fromkeys([*new.get(day, {}), *old.get(day, {})]))
        for task in sort_tasks_for_display(tasks, service_id):
            before = old.get(day, {}).get(task, [])
            after = new.get(day, {}).get(task, [])
            gone = list(difference(before, after))
            came = list(difference(after, before))
            where = (
                f"• {_short(day)} «{task}»: " if several
                else f"• {_short(day)} "
            )
            lines += [
                f"{where}{show(old_key)} → {show(new_key)}"
                for new_key, old_key in zip(came, gone)
            ]
            added = "добавлен — " if before else f"{nobody} → "
            lines += [f"{where}{added}{show(key)}" for key in came[len(gone):]]
            removed = gone[len(came):]
            if after:
                lines += [f"{where}удалён — {show(key)}" for key in removed]
            else:
                lines += [f"{where}{show(key)} → {nobody}" for key in removed]
    return lines


def validate_common_template(text: str) -> str:
    if not isinstance(text, str) or len(text) > 800:
        raise ValueError("Общее сообщение должно содержать не более 800 символов.")
    text = text.replace("\r\n", "\n").strip()
    if re.search(r"[{}]", re.sub(r"\{(?:service_name|month)\}", "", text)):
        raise ValueError("Допустимы только поля {service_name} и {month}.")
    if any(ord(ch) < 32 and ch not in "\n\t" or 0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        raise ValueError("В сообщении есть недопустимые символы.")
    return text


def common_message(service: dict, month: str, settings: dict | None) -> str:
    template = validate_common_template((settings or {}).get("plan_common_template") or "")
    if not template:
        return ""
    return render_template(template, service_name=service["name"],
                           month=month_title(*map(int, month.split("-"))), clean_empty_people_line=False)


def _with_publication_notes(title: str, common: str, extra_text: str) -> str:
    return "\n\n".join(part for part in (title, common, extra_text.strip()) if part)


def publication_is_update(registry, service: dict, plan: dict | None, *, connection=None) -> bool:
    """Use the same manual publication heading for preview, Telegram and MAX."""
    if not plan or not service.get("schedule_publication_show_changes", True):
        return False
    if plan.get("message_ids"):
        return True
    if not service.get("max_chat_id"):
        return False
    previous = registry.max_schedule_publication(service["id"], plan["month"], connection=connection)
    return bool(previous and previous["queued"])


def publication_title(service: dict, month: str, update: bool,
                      settings: dict | None = None, *, extra_text: str = "") -> str:
    """Заголовок графика в чате служения: при первой публикации или при
    обновлении (шаблоны «📝 Тексты»)."""
    year, month_number = map(int, month.split("-"))
    if "_publication_heading" in service:
        update = service["_publication_heading"] == "updated"
    template = (settings or {}).get(
        "plan_update_template" if update else "plan_title_template"
    ) or (DEFAULT_PLAN_UPDATE_TITLE if update else DEFAULT_PLAN_TITLE)
    title = render_template(
        template,
        service_name=service["name"],
        month=month_title(year, month_number),
    )
    return _with_publication_notes(title, common_message(service, month, settings), extra_text)


def _publication_title_signature(service, month, settings, extra_text, *, extra_after=False):
    # A retry can switch from the initial heading to the update heading.
    # Keep the pre-note signature (no suffix or a pair of rendered headings)
    # when retrying a publication that already reached Telegram.
    if not (service.get("_publication_heading") or extra_text or settings.get("plan_title_template") or settings.get("plan_update_template")):
        return ""
    values = [
        publication_title(service, month, False, settings),
        publication_title(service, month, True, settings)
        if service.get("schedule_publication_show_changes", True) else None,
    ]
    if extra_text:
        values.append(extra_text)
        if extra_after:
            values.append("after")
    return ":title:" + hashlib.sha256(json.dumps(values).encode()).hexdigest()


def published_baseline(plan: dict) -> dict:
    """График первой публикации месяца — от него изменения под закреплённым
    графиком (решение 17, 5б). Опубликован до 5б — прошлая утверждённая
    копия."""
    return plan.get("baseline") or {
        "slots": plan.get("approved") or {},
        "days": plan.get("approved_days") or {},
        **({"approved_one_off": plan["approved_one_off"]} if plan.get("approved_one_off") else {}),
    }


def _change_date(day: str, offset, settings=None) -> str:
    if offset is None:
        return phrase(settings, "usual_day")
    sunday = date.fromisoformat(day)
    if isinstance(offset, tuple):
        return " – ".join(_weekday_date(sunday + timedelta(days=n)) for n in offset)
    return _weekday_date(sunday + timedelta(days=offset))


def change_lines(plan: dict, people: list[dict], old_slots: dict,
                 old_days: dict, settings: dict | None = None,
                 show: Callable[[str], str] | None = None,
                 days_changed: bool | None = None) -> list[str]:
    """Изменения рабочей копии от old_slots/old_days: замены, разовые дни,
    «Изменены дни служения» (days_changed; None — после прошлого
    утверждения)."""
    names = _names(people)
    changes = plan_changes(
        old_slots, plan["slots"], names, phrase(settings, "nobody"), show,
        service_id=plan["service_id"],
    )
    for day in plan["dates"]:
        before = old_days.get(day, {})
        after = plan.get("days", {}).get(day, {})
        serving = {
            key for keys in plan["slots"].get(day, {}).values()
            for key in keys
        }
        for key in sorted(set(before) | set(after)):
            person, task = split_day_key(key)
            if (
                (key in before) == (key in after)
                and before.get(key) == after.get(key)
            ) or person not in serving:
                continue
            offset = after.get(key)
            changes.append(
                f"• {_short(day)} "
                + (show(person) if show else names.get(person, assignment_name(person)))
                + (f" ({task})" if task else "") + ": "
                + _change_date(day, offset, settings)
            )
    if plan.get("republish") if days_changed is None else days_changed:
        changes.append(phrase(settings, "days_changed"))
    return changes


_Assignment = TypeVar("_Assignment")


def tasks_in_plan_order(
    assignments: dict[str, list[_Assignment]], tasks: Sequence[dict],
) -> dict[str, list[_Assignment]]:
    """Restore the snapshot order after merging empty and occupied tasks. Keep legacy extras."""
    names = (task["name"] for task in tasks)
    return {name: assignments[name] for name in names if name in assignments} | assignments


def actual_date_lines(
    service_id: str, start: date, end: date, tasks: dict[str, list[_Assignment]],
    show: Callable[[str, _Assignment], str], *, labels: set[str] | None,
    sunday_only: bool, empty: str, marker: str | None = "🗓", flexible: bool = False,
    notes_by_day=None, omitted=(),
) -> list[str]:
    """Render a date with its tasks. A nested date under a week has no marker."""
    if service_id == "office_cleaning" and (flexible or start != end or start.weekday() != 6):
        label = _cleaning_date(start, end)
    elif flexible:
        label = _window_date(start, end if start != end else None)
    else:
        label = schedule_date_label(start, end, sunday_only=sunday_only)
    lines = [f"{marker} {label}" if marker else f"  {label}"]
    for task, keys in sort_tasks_for_display(tasks.items(), service_id, name=lambda item: item[0]):
        lines += schedule_task_lines(
            task, [show(task, key) for key in keys], empty="Нет" if task in omitted else empty,
            indent="  " if marker else "    ",
            show_label=labels is None or normalized_name(task) in labels,
        )
    lines += _note_lines(notes_by_day, start.isoformat())
    return lines


def excel_preview_lines(plan, people, window, *, empty: str = "—"):
    """Group imported rows by actual dates, even across adjacent schedule weeks."""
    by_key = {person["key"]: person for person in people}
    names = {key: display_name(person) for key, person in by_key.items()}
    groups: dict[tuple[date, date], dict[str, list[str]]] = {}
    anchors = {}
    omitted = {}
    tasks = display_tasks(plan)
    for task in tasks:
        name = task["name"]
        for day in plan["dates"]:
            anchor = date.fromisoformat(day)
            if day in task.get("skip_dates", ()):
                span = (anchor, anchor)
                groups.setdefault(span, {}).setdefault(name, [])
                omitted.setdefault(span, set()).add(name)
                continue
            for key in plan["slots"].get(day, {}).get(name, []) or [None]:
                person = by_key.get(key) or {"key": key}
                offset = specified_slot_offset(plan, person, day, name)
                if offset is not None:
                    start = end = offset
                elif task.get("window"):
                    start, end = task["window"]
                elif task.get("default_day") is not None:
                    start = end = task["default_day"]
                else:
                    start, end = window
                span = anchor + timedelta(days=start), anchor + timedelta(days=end)
                anchors.setdefault(day, span)
                keys = groups.setdefault(span, {}).setdefault(name, [])
                if key is not None:
                    keys.append(key)
    lines = []
    sunday_only = all(start == end and start.weekday() == 6 for start, end in groups)
    labels = {normalized_name(task["name"]) for task in tasks if _show_task_label(plan, task["name"])}
    actual_days = {start.isoformat() for start, _ in groups}
    emitted_note_days = set()
    for (start, end), roles in sorted(groups.items()):
        lines += ["", *actual_date_lines(
            plan["service_id"], start, end, roles,
            lambda _, key: names.get(key, assignment_name(key)),
            labels=labels, sunday_only=sunday_only, empty=empty,
            flexible=len(tasks) == 1 and "window" in tasks[0], omitted=omitted.get((start, end), ()),
        )]
        missing = [key for key, span in anchors.items() if key not in actual_days and span == (start, end)]
        lines += _note_lines(plan.get("schedule_notes"), start.isoformat(), *missing, emitted=emitted_note_days)
    for day in plan["dates"]:
        for task in tasks:
            name = task["name"]
            for moment, key in task_moments(plan, by_key, day, name):
                if moment.isoformat()[:7] != plan["month"]:
                    lines.append(
                        f"⚠️ {_weekday_date(moment)} {name} — {names.get(key, assignment_name(key))}: это лист "
                        f"«{_schedule_sheet_name(moment)}», на листе этого месяца её нет."
                    )
    return lines


def publication_text(service: dict, plan: dict, people: list[dict],
                     window: tuple[int, int] = (0, 0),
                     settings: dict | None = None, *,
                     update: bool | None = None, display_days: dict | None = None,
                     extra_text: str = "") -> str:
    """Утверждённый график для чата служения (с упоминаниями): дата, под
    ней задачи, под задачей — каждый человек на своей строке. При
    обновлении под графиком — все изменения с первой публикации."""
    by_key = {person["key"]: person for person in people}
    if update is None:
        update = plan["approved"] is not None
    update = update and service.get("schedule_publication_show_changes", True)
    change_plan = plan
    if display_days is not None:
        plan = {**plan, "days": display_days}
    empty = phrase(settings, "empty")

    links = {
        key: user_link(person.get("telegram_id"), display_name(person))
        for key, person in by_key.items()
    }
    lines = [
        publication_title(service, plan["month"], update, settings, extra_text=extra_text),
    ]
    emitted_note_days = set()
    for day in plan["dates"]:
        lines += ["", *plan_day_lines(
            plan, day, by_key, links, window, lambda *_: "", empty=empty, show_shortage=False,
            emitted_note_days=emitted_note_days,
        )]
    if plan.get("approval_warnings"):
        lines += ["", "⚠️ Утверждено с предупреждениями:"] + plan["approval_warnings"]
    if update:
        baseline = published_baseline(change_plan)
        changes = change_lines(
            change_plan, people, baseline["slots"], baseline["days"], settings,
            days_changed=bool(
                change_plan.get("republish") or baseline.get("days_changed")
            ),
        )
        if changes:
            lines += ["", phrase(settings, "changes")] + changes
    return "\n".join(lines)


def update_notice(service: dict, plan: dict, people: list[dict],
                  settings: dict | None = None, *, replacement_text: str | None = None) -> str | None:
    """Короткий ответ на закреплённый график при обновлении: только новые
    изменения (от прошлой утверждённой копии) с упоминаниями — правка
    сообщения в Telegram не уведомляет. None — сообщать нечего."""
    if plan["approved"] is None:
        return None
    by_key = {person["key"]: person for person in people}
    mentions = set()

    def link(key: str) -> str:
        person = by_key.get(key)
        if not person:
            return assignment_name(key)
        label = display_name(person)
        value = user_link(person["telegram_id"], label)
        if value != label:
            mentions.add(value)
        return value

    changes = change_lines(
        plan, people, plan["approved"], plan.get("approved_days") or {},
        settings, link,
    )
    if not changes:
        return None
    # В новом сообщении — изменения с первой публикации, а в ответе — с
    # последней. Сохраняем ответ и при потере упоминания снятого участника.
    if (replacement_text is not None
            and Counter(map(plain_text, changes)) <= Counter(replacement_text.splitlines())
            and all(mention in replacement_text for mention in mentions)):
        return None
    return "\n".join(
        [publication_title(service, plan["month"], True, settings), ""]
        + changes
    )


def _approved_identities(plan, people):
    """Saved owners for rendering and replacement replay, never additional task permissions."""
    items = list(plan.get("approved_one_off", ()))
    if not plan.get("approved") or not (items or plan.get("approved_exceptions")):
        return items
    known = {(item["sunday"], item["task"], item["key"]) for item in items}
    owners = {(item["sunday"], item["key"]): (item["name"], item["telegram_id"])
              for item in items if item["telegram_id"]}
    names = {person.get("telegram_id"): person["name"] for person in people or ()}
    for issue in plan.get("approved_exceptions", ()):
        day, key, account = issue["day"], issue["person"], issue["telegram_id"]
        if not account:
            continue
        name = key if names.get(account) == key else key.removesuffix(f" · {account}")
        owners.setdefault((day, key), (name, account))
    # As in _former_roster_keys, an account identifies all its slots on
    # the approved day. An overlap is recorded against a duty it never held.
    for (day, key), (name, account) in owners.items():
        for task, keys in plan["approved"].get(day, {}).items():
            if key not in keys or (day, task, key) in known:
                continue
            offset = (plan.get("approved_slot_days") or {}).get(day, {}).get(task, {}).get(key, 0)
            items.append({
                "sunday": day, "task": task, "key": key, "name": name, "telegram_id": account,
                "date": (date.fromisoformat(day) + timedelta(days=offset)).isoformat(),
            })
    return items


def _telegram_identities(plan, people):
    """Keep the original account for a retained assignment after qualification."""
    current = _approved_identities(plan, people)
    baseline = plan.get("baseline") or {}
    previous = baseline.get("last_telegram") or baseline
    if not previous.get("approved_one_off"):
        return current
    if (plan.get("telegram_approved_at") and plan["telegram_approved_at"] == plan.get("approved_at")
            and previous["slots"] == plan["approved"]):
        # A repost of the same approval cannot assign a departed member's
        # place to the new owner of the plain roster key.
        # Legacy Telegram snapshots did not include qualified exceptions.
        recorded = {(item["sunday"], item["task"], item["key"]) for item in previous["approved_one_off"]}
        return previous["approved_one_off"] + [
            item for item in current if (item["sunday"], item["task"], item["key"]) not in recorded
        ]
    if not people:
        return current
    owners = {person["key"]: person.get("telegram_id") for person in people}
    old_people = approved_assignment_people(previous, people)
    saved = {(item["sunday"], item["task"], item["key"]) for item in current}
    for item in previous["approved_one_off"]:
        day, task, old = item["sunday"], item["task"], item["key"]
        person = old_people[day, task, old]
        if not item["telegram_id"] or not person["telegram_id"]:
            continue
        keys = plan["approved"].get(day, {}).get(task, ())
        key = person["key"] if person["key"] in keys else old
        if (key not in keys or (day, task, key) in saved
                or owners.get(key, person["telegram_id"]) != person["telegram_id"]):
            continue
        offset = (plan.get("approved_slot_days") or {}).get(day, {}).get(task, {}).get(key)
        actual = item["date"] if offset is None else (date.fromisoformat(day) + timedelta(days=offset)).isoformat()
        current.append({**item, "key": key, "date": actual})
    return current


def telegram_schedule_snapshot(plan, people=None):
    """Keep the dates on the approved post independent of later personal and task settings."""
    snapshot = {
        "slots": plan["approved"], "days": plan.get("approved_days") or {},
        "tasks": plan.get("approved_tasks") or plan["tasks"],
    }
    ranged = len(snapshot["tasks"]) == 1 and "window" in snapshot["tasks"][0]
    if ranged:
        # A flexible period does not become an assignment on its first day.
        offsets = plan.get("approved_fixed_days") or approved_fixed_days(snapshot, [])
    else:
        # Like approved_publication_preview, consult live personal days only for
        # legacy approvals without a frozen assignment-day snapshot.
        offsets = approved_slot_days(snapshot, [] if plan.get("approved_slot_days") else people or [])
        for day, tasks in (plan.get("approved_slot_days") or {}).items():
            for task, entries in tasks.items():
                offsets.setdefault(day, {}).setdefault(task, {}).update(entries)
    identities = _telegram_identities(plan, people)
    return {
        "slots": snapshot["slots"], "days": snapshot["days"], "slot_days": offsets,
        "window": snapshot["tasks"][0]["window"] if ranged else None,
        **({"approved_one_off": identities} if identities else {}),
    }


def _notice_period(snapshot, day, task, key):
    offset = snapshot["slot_days"].get(day, {}).get(task, {}).get(key)
    if offset is not None or not snapshot.get("window"):
        return offset
    start, end = snapshot["window"]
    return start if start == end else (start, end)


def _notice_days(previous, current):
    if "slot_days" not in previous:
        return previous["days"], current["days"]
    before, after = {}, {}
    for day, tasks in current["slots"].items():
        explicit = current["days"].get(day, {})
        for task, keys in tasks.items():
            former = previous["slots"].get(day, {}).get(task, [])
            for key in keys:
                task_key = task_day_key(key, task)
                if key not in former:
                    # Preserve a one-off date accompanying a new assignment.
                    override = task_key if task_key in explicit else key
                    if override in explicit:
                        after.setdefault(day, {})[override] = explicit[override]
                    continue
                for source, target in ((previous, before), (current, after)):
                    offset = _notice_period(source, day, task, key)
                    if offset is not None:
                        target.setdefault(day, {})[task_key] = offset
    return before, after


def approval_window_changes(current, draft, people):
    """Assignment lists are keyed by start date, so compare flexible periods separately."""
    previous_tasks = current.get("approved_tasks") or current["tasks"]
    if not any(len(tasks) == 1 and tasks[0].get("window") for tasks in (previous_tasks, draft["tasks"])):
        return []
    previous = telegram_schedule_snapshot(current, people)
    proposed = telegram_schedule_snapshot({
        "approved": draft["slots"], "approved_days": draft["days"], "tasks": draft["tasks"],
        "approved_fixed_days": approved_fixed_days(draft, people),
        "approved_slot_days": approved_slot_days(draft, people),
    })
    before, after = _notice_days(previous, proposed)
    names = _names(people)
    changes = []
    for day, assignments in before.items():
        for key, old in assignments.items():
            new = after.get(day, {}).get(key)
            if old != new and (isinstance(old, tuple) or isinstance(new, tuple)):
                person, task = split_day_key(key)
                changes.append(
                    f"• {_short(day)} «{task}» {names.get(person, assignment_name(person))} — "
                    f"{_change_date(day, old)} → {_change_date(day, new)}"
                )
    return changes


def approved_update_notice(registry, service, plan, *, replacement_text=None):
    """Compare the approved month to the last Telegram post, ignoring newer drafts."""
    previous = (plan.get("baseline") or {}).get("last_telegram")
    if not previous or not publication_in_current_chat(service, plan):
        return None
    people = registry.readiness_people(service["id"])
    current = telegram_schedule_snapshot(plan, people)
    people, previous = _publication_view(plan, people, previous)
    before, after = _notice_days(previous, current)
    snapshot = visible_schedule(registry, {
        **plan, "slots": plan["approved"], "days": after,
        "dates": sorted(plan["approved"]), "tasks": plan.get("approved_tasks") or plan["tasks"],
        "approved": previous["slots"], "approved_days": before, "republish": False,
    })
    return update_notice(
        service, snapshot, people,
        registry.get_readiness_settings(service["id"]), replacement_text=replacement_text,
    )


def _columns(registry, service_id: str) -> list[ScheduleColumn]:
    service = next(
        (item for item in registry.service_catalog() if item.id == service_id),
        None,
    )
    if service is None or not service.columns:
        return [ScheduleColumn(
            headers=(service.name if service else service_id,), layout="pairs",
        )]
    return list(service.columns)


def task_moments(plan: dict, by_key: dict, day: str,
                 task: str, *, approved: bool = False) -> list[tuple[date, str]]:
    """Фактические дни назначений рабочей копии; approved=True читает
    сохранённые дни утверждённого графика вместо текущих настроек."""
    sunday = date.fromisoformat(day)
    approved_offset = (
        plan.get("approved_slot_days", {})
        .get(day, {}).get(task, {})
    ) if approved else {}
    return [
        (
            sunday + timedelta(
                # Не из состава (имя из Excel) — разовый день по ключу.
                days=approved_offset[key] if key in approved_offset else
                slot_offset(
                    plan, by_key.get(key) or {"key": key}, day, task
                ) or 0
            ),
            key,
        )
        for key in plan["slots"].get(day, {}).get(task, [])
    ]


def excel_plan(registry, service_id: str, year: int, month: int,
               events: list, *, discover_tasks: bool = False) -> dict:
    """График месяца из событий Excel (решение 15): воскресенья месяца,
    задачи графика, люди — ключами состава (по имени; неизвестные и
    неоднозначные — именем как в файле). Задача со своим днём (среда
    перед воскресеньем) — в его воскресенье; фактический день каждого
    назначения сохранён разовым днём. → dates, tasks, slots, days, unbound (не привязаны),
    skipped (даты не воскресенья месяца: «ср 11.11 спевка» — у задачи нет
    своего дня)."""
    people = registry.readiness_people(service_id)
    keys: dict[str, list[str]] = {}
    for person in people:
        keys.setdefault(normalized_name(person["name"]), []).append(person["key"])
    by_key = {person["key"]: person for person in people}
    from . import task_calendar
    tasks = task_calendar.apply(registry, service_id, month_key(year, month), plan_tasks(registry, service_id))
    skipped_dates = {t["name"]: t.get("skip_dates", ()) for t in tasks}
    events = [event for event in events if event.service_id == service_id]
    discovered: dict[str, str] = {}
    roster_assignments: set[tuple[str, str]] = set()
    if discover_tasks:
        names = {task["name"] for task in tasks}
        reserved = {
            normalized_name(name)
            for task in registry.list_service_tasks(service_id)
            for name in (task["name"], *task["aliases"])
        }
        for event in events:
            if (event.event_date.year, event.event_date.month) != (year, month):
                continue
            for assignment in event.assignments:
                if assignment.is_informational or not assignment.name or assignment.name.strip().casefold() == "нет":
                    continue
                task = assignment.task
                if task not in names:
                    normalized = normalized_name(task)
                    if normalized in reserved:
                        continue
                    task = discovered.setdefault(normalized, task)
                    if task not in names:
                        names.add(task)
                        tasks.append({
                            "name": task, "needed": 1, "max": 1, "implicit": False,
                            "day": None, "difficulty": 1,
                        })
                found = keys.get(normalized_name(assignment.name), [])
                if len(found) < 2:
                    roster_assignments.add((task, found[0] if found else assignment.name))
    expects_sunday_header = window_of(registry, service_id) == (0, 0) and any(
        task.get("day") in (None, 0) for task in tasks
    )
    names = {task["name"] for task in tasks}
    own_days = {
        task["name"]: task["day"] for task in tasks if task.get("day") is not None
    }
    dates = free_run(service_id, year, month)["dates"]
    slots = {day: {task["name"]: [] for task in tasks} for day in dates}
    days: dict = {}
    unbound: list[str] = []
    skipped: list[str] = []
    found_dates = {event.event_date.isoformat() for event in events} if expects_sunday_header else set()
    for block in week_events(events, own_days):
        day = block["date"].isoformat()
        if day not in slots:
            if block["date"].weekday() != 6 and (
                block["date"].year, block["date"].month
            ) == (year, month):
                skipped += [
                    f"{_weekday_date(block['date'])} {item.task}"
                    for item in block["assignments"]
                    if not item.is_informational and item.name
                ]
            continue
        if not expects_sunday_header:
            found_dates.add(day)
        for assignment, moment in zip(block["assignments"], block["moments"]):
            if (
                assignment.is_informational or not assignment.name
            ):
                continue
            task = assignment.task
            new_task = discovered.get(normalized_name(task))
            if new_task is not None:
                if (moment.year, moment.month) != (year, month):
                    continue
                task = new_task
            if task not in names:
                continue
            absent = assignment.name.strip().casefold() == "нет"
            if absent != (day in skipped_dates.get(task, ())):
                raise ValueError(f"{day} · {task}: Excel и даты задачи расходятся. Проверьте календарь и файл.")
            if absent:
                continue
            found = keys.get(normalized_name(assignment.name), [])
            key = found[0] if len(found) == 1 else assignment.name
            people_slot = slots[day][task]
            if key not in people_slot:
                people_slot.append(key)
            if not (by_key.get(key) or {}).get("telegram_id"):
                if assignment.name not in unbound:
                    unbound.append(assignment.name)
            days.setdefault(day, {})[
                task_day_key(key, task)
            ] = (moment - block["date"]).days
    # Only the selected month is confirmed. An adjacent assignment (for
    # example Wednesday before the first Sunday) keeps its saved notes.
    notes_by_day = _assembly_notes(
        (service_id, event.event_date.isoformat(), item.task, item.name)
        for event in events if (event.event_date.year, event.event_date.month) == (year, month)
        for item in event.assignments if item.is_informational
    )
    first, last = date(year, month, 1), month_end(year, month)
    before = (first - timedelta(days=6)).isoformat()
    after = (last + timedelta(days=6)).isoformat()
    notes_by_day.update({
        day: notes for day, notes in _saved_schedule_notes(registry, service_id).items()
        if before <= day < first.isoformat() or last.isoformat() < day <= after
    })
    return {
        "dates": dates, "tasks": tasks, "slots": slots, "days": days,
        "schedule_notes": notes_by_day,
        "roster_assignments": sorted(roster_assignments),
        "new_tasks": list(discovered.values()),
        "missing_dates": [day for day in dates if day not in found_dates],
        "unbound": unbound, "skipped": list(dict.fromkeys(skipped)),
    }


_FORMER_SUFFIX = " · \x00former:"


def _unlinked_one_off(item: dict) -> str:
    """Keep distinct identities in copied drafts without exposing an account in the web key."""
    identity = str(item["telegram_id"] or item["key"])
    return item["name"] + _FORMER_SUFFIX + hashlib.sha256(identity.encode()).hexdigest()[:20]


def assignment_name(key: str) -> str:
    """Display a missing assignee without the internal key copied into a web draft."""
    name, sep, suffix = key.rpartition(" · ")
    if sep and (suffix.isdecimal() or suffix == "без Telegram"):
        return name
    return key.partition(_FORMER_SUFFIX)[0]


def approved_assignment_people(plan, people):
    """Resolve each approved exception without inheriting a namesake's account."""
    identities = _approved_identities(plan, people)
    if not identities:
        return {}
    by_id = {person["telegram_id"]: person for person in people if person.get("telegram_id")}
    for person in people:
        for prior in person.get("previous_telegram_ids", ()):
            by_id.setdefault(prior, person)
    by_key = {person["key"]: person for person in people}
    resolved = {}
    for item in identities:
        key, name, account = item["key"], item["name"], item["telegram_id"]
        person = by_id.get(account) if account else by_key.get(key)
        if not person or person["name"] != name or not person["in_roster"]:
            person = {"key": _unlinked_one_off(item), "name": name, "telegram_id": None, "tasks": []}
        resolved[item["sunday"], item["task"], key] = person
    return resolved


def rekey_assignments(plan, aliases):
    """Translate a copy of the assignment and date keys together, leaving stored snapshots intact."""
    if not aliases:
        return plan

    def day_key(value):
        key, task = split_day_key(value)
        key = aliases.get(key, key)
        return task_day_key(key, task) if task is not None else key

    result = {**plan}
    result["slots"] = {
        day: {task: [aliases.get(key, key) for key in keys] for task, keys in tasks.items()}
        for day, tasks in plan["slots"].items()
    }
    result["days"] = {
        day: {day_key(key): offset for key, offset in entries.items()}
        for day, entries in plan["days"].items()
    }
    for field in ("approved_slot_days", "approved_fixed_days", "slot_days"):
        if field in plan:
            result[field] = {
                day: {task: {aliases.get(key, key): offset for key, offset in entries.items()}
                      for task, entries in tasks.items()}
                for day, tasks in plan[field].items()
            }
    return result


def _publication_view(plan, people, previous):
    """Keep distinct identities in the comparison when a roster key is reused."""
    identities = _telegram_identities(plan, people)
    if not identities and not previous.get("approved_one_off"):
        return people, previous
    by_key = {person["key"]: person for person in people}
    for (_, _, key), person in approved_assignment_people({"approved_one_off": identities}, people).items():
        by_key[key] = {**person, "key": key}
    old_people = approved_assignment_people(previous, people)
    if not old_people:
        return list(by_key.values()), previous
    # Prefer the key in the current approval. A live roster key can change
    # independently of either approval when a namesake joins or leaves.
    accounts = {item["telegram_id"]: item["key"] for item in identities if item["telegram_id"]}
    aliases = {}
    for index, item in enumerate(previous["approved_one_off"]):
        day, task, key = item["sunday"], item["task"], item["key"]
        account = item["telegram_id"]
        if not account or key in aliases:
            continue
        historical = old_people[day, task, key]
        live = historical.get("telegram_id") or account
        alias = accounts.get(account, accounts.get(live, historical["key"]))
        if account not in accounts and live not in accounts and by_key.get(alias, {}).get("telegram_id") != live:
            # The removed participant must remain distinct from a new owner
            # of the same plain name, even on the same day and task.
            alias = f"\x00previous:{index}"
            by_key[alias] = {**historical, "key": alias}
        if alias != key:
            aliases[key] = alias
    return list(by_key.values()), rekey_assignments(previous, aliases)


def plan_events(plan: dict, people: list[dict], *, keyed: bool = False) -> list[ServiceEvent]:
    """Утверждённый график бота как события графика (решение 15): по ним
    — напоминания и замены. Задача со своим днём — событием своей даты
    (как в Excel), разовый день человека учитывается."""
    if plan.get("approved") is None:
        return []
    # Задачи и дни — как утверждено (рабочая копия может быть уже
    # переименована или с другим днём задачи). Задача утверждённых
    # назначений не из снимка (снимок миграции из уже переименованной
    # копии) — без своего дня, но не теряется.
    tasks = list(plan.get("approved_tasks") or [])
    known = {task["name"] for task in tasks}
    tasks += [
        {"name": name}
        for name in dict.fromkeys(
            task for day_tasks in plan["approved"].values()
            for task in day_tasks
        )
        if name not in known
    ]
    published = {
        **plan, "slots": plan["approved"], "tasks": tasks,
        "days": plan.get("approved_days") or {},
        "approved_slot_days": plan.get("approved_slot_days") or {},
    }
    names = _names(people)
    by_key = {person["key"]: person for person in people}
    one_off = approved_assignment_people(plan, people)
    former_keys = {} if keyed else ServiceRegistry._former_roster_keys(people, plan["approved"])
    events: dict[date, list[ServiceAssignment]] = {}
    for day in sorted(plan["approved"]):
        events.setdefault(date.fromisoformat(day), [])
        for task in tasks:
            for moment, key in task_moments(
                published, by_key, day, task["name"], approved=True
            ):
                # The saved key selects the frozen day. Only the displayed
                # name changes when the account no longer needs a suffix.
                value = key if keyed else names.get(
                    key, former_keys.get((day, task["name"], key), key.partition(_FORMER_SUFFIX)[0]),
                )
                assigned = one_off.get((day, task["name"], key))
                if assigned:
                    value = assigned["key" if keyed else "name"]
                events.setdefault(moment, []).append(ServiceAssignment(task["name"], value))
    return [
        ServiceEvent(plan["service_id"], moment, tuple(items))
        for moment, items in sorted(events.items())
    ]


_AMBIGUOUS_REPLACEMENT = "Замена относится к нескольким назначениям с одинаковым именем. Уточните замену."


def _draft_replacement_keys(moments, rows, task, people, source_names, saved_people):
    """Replay saved spellings first. Only the last substitute needs a roster key."""
    names = [source_names.get(key, key) for _, key in moments]
    changed = {}
    for moment, replacements in rows.items():
        indexes = [index for index, (day, _) in enumerate(moments) if day == moment]
        source = {task: [names[i] for i in indexes]}
        counts = Counter(source[task])
        for row in replacements:
            if counts[row["old_name"]] > 1:
                raise ValueError(_AMBIGUOUS_REPLACEMENT)
            if counts.pop(row["old_name"], 0):
                counts[row["new_name"]] += 1
        for index in indexes:
            chain = replacements_for_assignments({task: [names[index]]}, replacements)
            if chain:
                changed[index] = chain[-1]
                names[index] = chain[-1]["new_name"]
        # A saved override can outlive its original slot. apply_replacements
        # collapses identical labels, so check duplicates by roster key below.
        effective = apply_replacements(source, replacements)[task]
        if set(effective) != {names[i] for i in indexes}:
            raise ValueError("Не удалось однозначно определить исходное назначение замены.")
    result = [key for _, key in moments]
    for index, row in changed.items():
        account = current_roster_account(people, row.get("telegram_id"))
        matches = [
            person for person in people
            if (person["telegram_id"] == account if account else person["name"] == row["new_name"])
        ]
        if not matches:
            raise ValueError(
                f"«{row['new_name']}» нет в составе служения. Добавьте участника и проверьте его задачи."
            )
        if len(matches) != 1 or sum(p["key"] == matches[0]["key"] for p in people) != 1:
            raise ValueError(f"Не удалось однозначно определить участника «{row['new_name']}».")
        person, = matches
        if task not in person["tasks"]:
            raise ValueError(f"У «{person['name']}» нет допуска к задаче «{task}».")
        result[index] = person["key"]
    # Compare identities without rewriting the retained keys or their dates.
    if len({saved_people.get(key, {}).get("key", key) for key in result}) != len(result):
        raise ValueError("Один участник получит два назначения на эту задачу. Проверьте замены.")
    return result


def _replacement_windows(day, keys, window, fixed):
    """The first day alone cannot distinguish a flexible period from a fixed assignment."""
    if not window:
        return {}
    sunday = date.fromisoformat(day)
    bounds = tuple((sunday + timedelta(days=offset)).isoformat() for offset in window)
    return {key: bounds for key in keys if key not in fixed}


def _draft_replacement_offsets(plan, by_key, day, task, moments, proposed, current, *,
                               source_windows, draft_window):
    """Keep actual dates with task-specific overrides. Never narrow a flexible period."""
    offsets = {}
    sunday = date.fromisoformat(day)
    for (moment, old), key in zip(moments, proposed):
        if old == key and key in current:
            continue
        if key not in by_key or task not in by_key[key]["tasks"]:
            name = by_key.get(key, {}).get("name", assignment_name(key))
            raise ValueError(f"Проверьте состав и допуск «{name}» к задаче «{task}».")
        expected = (moment - sunday).days
        actual = slot_offset(plan, by_key[key], day, task) or 0
        flexible = draft_window if specified_slot_offset(plan, by_key[key], day, task) is None else None
        if old in source_windows:
            target = _replacement_windows(day, [key], flexible, {})
            if source_windows[old] != target.get(key) or actual != expected:
                raise ValueError("Период назначения изменился. Уточните дни в черновике.")
        elif actual != expected or flexible:
            offsets[key] = expected
    return offsets


def draft_replacement_options(registry, plan: dict, *, connection=None, source_day: str | None = None) -> list[dict]:
    """One choice per source Sunday and task. Never mix conflicting task rosters."""
    if not plan.get("approved"):
        return []
    if connection is None:
        with registry._connection() as db:
            db.execute("BEGIN")
            return draft_replacement_options(registry, plan, connection=db, source_day=source_day)
    service_id = plan["service_id"]
    hidden = disabled_schedule_tasks(registry.list_service_tasks(service_id, connection=connection))
    people = registry.readiness_people(service_id, connection=connection)
    by_key = {person["key"]: person for person in people}
    # Replacement chains store plain names, including when a former
    # disambiguated key is no longer present in the roster.
    saved_people = _saved_roster_people(people, plan["approved"])
    source_names = _names(people)
    source_names.update((key, person["name"]) for key, person in saved_people.items())
    identities = _approved_identities(plan, people)
    source_names.update(_names(identities))
    copied = {}
    for item in identities:
        key = _unlinked_one_off(item)
        if key in plan["slots"].get(item["sunday"], {}).get(item["task"], ()):
            copied.setdefault((item["sunday"], item["task"]), {})[item["key"]] = key
            source_names[key] = item["name"]
    published = {
        **plan, "slots": plan["approved"], "tasks": plan.get("approved_tasks") or [],
        "days": plan.get("approved_days") or {},
    }
    source_tasks = {item["name"]: item for item in published["tasks"]}
    draft_tasks = {item["name"]: item for item in plan["tasks"]}
    fixed = plan.get("approved_fixed_days") or approved_fixed_days(published, [])
    draft_fixed = approved_fixed_days(plan, people)
    replacements = {}
    options = []
    for day, tasks in sorted(plan["approved"].items()):
        if source_day is not None and day != source_day:
            continue
        for task, original in tasks.items():
            if normalized_name(task) in hidden or day in draft_tasks.get(task, {}).get("skip_dates", ()):
                continue
            moments = task_moments(published, by_key, day, task, approved=True)
            rows = {}
            for moment in dict.fromkeys(moment for moment, _ in moments):
                if moment not in replacements:
                    replacements[moment] = registry.list_replacements(
                        service_id, moment.isoformat(), include_source=True, connection=connection,
                    )
                for row in replacements[moment]:
                    if row["source_sunday"] == day and row["task"] == task:
                        rows.setdefault(moment, []).append(row)
            if not rows:
                continue
            current = list(plan["slots"].get(day, {}).get(task, []))
            draft_moments = task_moments(plan, by_key, day, task)
            current_dates = {key: moment.isoformat() for moment, key in draft_moments}
            draft_window = draft_tasks.get(task, {}).get("window")
            current_windows = _replacement_windows(
                day, current, draft_window, draft_fixed.get(day, {}).get(task, {}),
            )
            source_windows = _replacement_windows(
                day, original, source_tasks.get(task, {}).get("window"), fixed.get(day, {}).get(task, {}),
            )
            # A copied draft already uses stable keys for departed members.
            # Translate the source only, never an incoming substitute's key.
            aliases = copied.get((day, task))
            if aliases:
                original = [aliases.get(key, key) for key in original]
                moments = [(moment, aliases.get(key, key)) for moment, key in moments]
                source_windows = {aliases.get(key, key): span for key, span in source_windows.items()}
            option = {
                "day": day, "task": task, "current": current, "proposed": list(current),
                "current_dates": current_dates, "proposed_dates": dict(current_dates),
                "current_windows": current_windows, "proposed_windows": dict(current_windows),
                "conflict": Counter(draft_moments) != Counter(moments) or current_windows != source_windows,
                "offsets": {}, "error": "",
            }
            try:
                if day not in plan["dates"] or task not in draft_tasks:
                    raise ValueError("В черновике нет этой даты или задачи. Проверьте график.")
                proposed = _draft_replacement_keys(moments, rows, task, people, source_names, saved_people)
                if proposed == original:
                    continue
                offsets = _draft_replacement_offsets(
                    plan, by_key, day, task, moments, proposed, current,
                    source_windows=source_windows, draft_window=draft_window,
                )
                if Counter(current) == Counter(proposed) and not offsets:
                    continue
                proposed_dates = {
                    key: current_dates.get(key, moment.isoformat()) if old == key else moment.isoformat()
                    for (moment, old), key in zip(moments, proposed)
                }
                proposed_windows = {}
                for old, key in zip(original, proposed):
                    windows = current_windows if old == key and key in current else source_windows
                    if old in windows:
                        proposed_windows[key] = windows[old]
                option.update(proposed=proposed, proposed_dates=proposed_dates,
                              proposed_windows=proposed_windows, offsets=offsets)
            except ValueError as exc:
                option["error"] = str(exc)
            options.append(option)
    return options


def _apply_assignment_replacements(
    assignments: dict[str, list[str]], replacements: list[dict], people: list[dict],
    *, keyed: bool = False, other_assignments: dict[str, list[str]] | None = None,
    replacement_people: dict[str, dict] | None = None,
    replacement_day: date | None = None,
    overview_warnings: dict[tuple[date, str], set[str]] | None = None,
) -> dict[str, list[str]]:
    if not keyed:
        if other_assignments is None:
            return apply_replacements(assignments, replacements)
    by_key = {person["key"]: person for person in people}
    if replacement_people is not None:
        by_key.update(replacement_people)

    def assigned_keys(name, assigned):
        return [key for key in assigned
                if by_key.get(key, {}).get("name", key.partition(_FORMER_SUFFIX)[0]) == name]

    def person_key(
        name: str, task: str, telegram_id: int | None = None,
        assigned: Sequence[str] = (), *, require_unique: bool = False,
        username: str = "", alias_key: str | None = None,
    ) -> str:
        if telegram_id:
            telegram_id = current_roster_account(people, telegram_id)
            matches = [person["key"] for person in people
                       if person["telegram_id"] == telegram_id]
        else:
            matches = assigned_keys(name, assigned)
            # A saved alias can also be the roster name of a different assignee.
            if not matches and alias_key in assigned:
                return alias_key
            if not matches:
                matches = [person["key"] for person in people
                           if person["name"] == name and task in person["tasks"]]
            if require_unique and len(matches) > 1:
                from .assignment_fields import AssignmentFieldResolutionError

                raise AssignmentFieldResolutionError(
                    "Нельзя однозначно определить участника сохранённой замены: "
                    "на одну дату назначены тёзки. Уточните назначения или дату задачи."
                )
        if len(matches) == 1:
            return matches[0]
        if not matches and telegram_id and replacement_people is not None:
            key = "\x1freplacement:" + json.dumps(
                [replacement_day.isoformat() if replacement_day else None, task, telegram_id],
                ensure_ascii=False,
            )
            person = {
                "key": key, "name": name, "telegram_id": telegram_id,
                "username": username, "tasks": [],
            }
            replacement_people[key] = person
            by_key[key] = person
            return key
        return name

    def keyed_assignments(values):
        return {
            task: [key if key in by_key else person_key(key, task) for key in keys]
            for task, keys in values.items()
        } if keyed else values

    current = keyed_assignments(assignments)
    others = keyed_assignments(other_assignments or {})
    # A previous replacement may have used the Telegram display name. Its
    # next link still uses that spelling, while the keyed list holds the ID's
    # roster key. Keep the mapping local to the task and this date.
    replacement_keys = {}
    blocked = set()
    for replacement in replacements:
        task = replacement["task"]
        old = replacement["old_name"]
        alias = replacement_keys.pop((task, old), None)
        assigned = tuple(dict.fromkeys([*current.get(task, ()), *others.get(task, ())]))
        if overview_warnings is not None and replacement_day is not None:
            # Each earlier replacement may have added a namesake or merged
            # two slots into one. Count accounts on the effective task now.
            matches = assigned_keys(old, assigned)
            if alias in assigned:
                matches.append(alias)
            accounts = {by_key.get(key, {}).get("telegram_id") or key for key in matches}
            if len(accounts) > 1 or (task, old) in blocked:
                blocked.add((task, replacement["new_name"]))
                overview_warnings.setdefault((replacement_day, task), set()).add(old)
                continue
        item = {
            **replacement,
            "old_name": person_key(
                old, task, alias_key=alias, assigned=assigned,
                require_unique=other_assignments is not None,
            ) if keyed else old,
            "new_name": person_key(
                replacement["new_name"], task, replacement.get("telegram_id"),
                username=replacement.get("username") or "",
            ) if keyed else replacement["new_name"],
        }
        if keyed and by_key.get(item["new_name"], {}).get("name") != replacement["new_name"]:
            replacement_keys[task, replacement["new_name"]] = item["new_name"]
        belongs_elsewhere = (
            item["old_name"] not in current.get(task, ())
            and item["old_name"] in others.get(task, ())
        )
        # Track the other block's chain without dropping unowned saved overrides.
        if item["old_name"] in others.get(task, ()):
            others = apply_replacements(others, [item])
        if not belongs_elsewhere:
            current = apply_replacements(current, [item])
    return current


def _draft_as_approved(plan, people, *, identities=()):
    return {
        **plan, "approved": plan["slots"],
        "approved_tasks": plan["tasks"], "approved_days": plan["days"],
        "approved_slot_days": approved_slot_days(plan, people),
        "approved_one_off": identities, "approved_exceptions": [],
    }


def _effective_plan_assignments(registry, plan: dict, people: list[dict], *,
                                draft: bool = False, keyed: bool = False,
                                source_sunday: str | None = None,
                                replacement_people: dict[str, dict] | None = None,
                                replacement_sources: dict[str, list[str]] | None = None,
                                overview_warnings: dict[tuple[date, str], set[str]] | None = None,
                                connection=None, with_replacements: bool = True,
                                ) -> dict[date, dict[str, list[str]]]:
    if draft:
        plan = _draft_as_approved(plan, people)
    # Frozen offsets still use the original keys. Only after plan_events
    # computes each date can we merge aliases before the first replacement.
    saved_people = _saved_roster_people(people, plan["approved"]) if keyed else {}

    def event_key(assignment):
        key = assignment.name
        return saved_people.get(key, {}).get("key", key)

    identities = _approved_identities(plan, people)
    if keyed and replacement_people is not None:
        # Keep the disambiguation key internal. Public templates show only the name.
        for item in identities:
            key = _unlinked_one_off(item)
            replacement_people.setdefault(key, {
                "key": key, "name": item["name"], "telegram_id": None, "tasks": [],
            })
    if replacement_sources is not None and identities:
        # A fixed or flexible subset may still use the old disambiguated key.
        # Replacement chains are stored under the original full name.
        saved = {(item["task"], item["key"]): item["name"] for item in identities
                 if item["sunday"] == source_sunday}
        replacement_sources = {
            task: [saved.get((task, key), key) for key in keys]
            for task, keys in replacement_sources.items()
        }
    other_events = []
    if source_sunday is not None:
        sunday = date.fromisoformat(source_sunday)
        # Offsets -6..+6 can make nearby Sunday blocks overlap across months.
        months = {
            (sunday + timedelta(days=offset)).strftime("%Y-%m")
            for offset in (-14, 0, 14)
        }
        read_options = {"connection": connection} if connection is not None else {}
        for month in sorted(months):
            candidate = (
                plan if month == source_sunday[:7]
                else registry.get_schedule_plan(plan["service_id"], month, **read_options)
            )
            if candidate is None or candidate.get("approved") is None:
                continue
            if keyed and candidate is not plan:
                saved_people.update(_saved_roster_people(people, candidate["approved"]))
            other_events.extend(plan_events({
                **candidate, "approved": {
                    day: slots for day, slots in candidate["approved"].items()
                    if day != source_sunday
                },
            }, people, keyed=keyed))
        plan = {
            **plan, "approved": {
                source_sunday: plan["approved"].get(source_sunday, {}),
            },
        }
    if replacement_people is not None:
        replacement_people.update(saved_people)
    tasks = {task["name"]: task for task in plan.get("approved_tasks") or []}
    for slots in plan["approved"].values():
        for task in slots:
            tasks.setdefault(task, {"name": task})
    assignments: dict[date, dict[str, list[str]]] = {}
    saved_tasks = {"tasks": list(tasks.values())}
    for day_key, slots in plan["approved"].items():
        for task in tasks:
            if slots.get(task) or day_key in tasks[task].get("skip_dates", ()):
                continue
            moment = date.fromisoformat(day_key) + timedelta(
                days=slot_offset(saved_tasks, None, day_key, task) or 0,
            )
            assignments.setdefault(moment, {}).setdefault(task, [])
    replacement_scope = {}
    if source_sunday is not None:
        replacement_scope["source_sunday"] = source_sunday
    if connection is not None:
        replacement_scope["connection"] = connection
    for event in plan_events(plan, people, keyed=keyed):
        if not event.assignments:
            continue
        day = assignments.setdefault(event.event_date, {})
        event_tasks: dict[str, list[str]] = {}
        for assignment in event.assignments:
            event_tasks.setdefault(assignment.task, []).append(event_key(assignment))
        replacements = [] if draft or not with_replacements else registry.list_replacements(
            plan["service_id"], event.event_date.isoformat(), **replacement_scope,
        )
        if replacement_sources is not None:
            replacements = replacements_for_assignments(
                replacement_sources, replacements,
            )
        current = _apply_assignment_replacements(
            event_tasks, replacements, people, keyed=keyed,
            other_assignments=(
                {
                    task: [
                        event_key(assignment) for other in other_events
                        if other.event_date == event.event_date
                        for assignment in other.assignments if assignment.task == task
                    ]
                    for task in event_tasks
                } if source_sunday is not None else None
            ),
            replacement_people=replacement_people,
            replacement_day=event.event_date,
            overview_warnings=overview_warnings,
        )
        for task, info in current.items():
            names = day.setdefault(task, [])
            for name in task_assignment_names(info):
                if name not in names:
                    names.append(name)
    return assignments


def approved_range_window(registry, service_id: str, sunday: date) -> tuple | None:
    """Диапазон утверждённой недели без чтения замен и состава."""
    plan = registry.get_schedule_plan(service_id, sunday.strftime("%Y-%m"))
    return _approved_range_window(plan, sunday)


def _approved_range_window(plan: dict | None, sunday: date) -> tuple | None:
    if plan is None or plan.get("approved") is None:
        return None
    tasks = plan.get("approved_tasks") or []
    if len(tasks) != 1:
        return None
    if sunday.isoformat() in tasks[0].get("skip_dates", ()) or sunday.isoformat() not in plan["approved"]:
        return None
    window = tasks[0].get("window")
    if window is None:
        if plan.get("service_id") != "office_cleaning":
            return None
        day = tasks[0].get("day")
        if day is None and tasks[0].get("default_day") in (None, 0):
            day = 0
        if type(day) is not int:
            return None
        window = [day, day]
    if (
        not isinstance(window, (list, tuple)) or len(window) != 2
        or any(type(day) is not int or not -6 <= day <= 6 for day in window)
        or window[0] > window[1]
    ):
        raise ValueError("Некорректный диапазон утверждённого графика.")
    return tuple(window), tasks[0]["name"]


def approved_range_week(registry, service_id: str, sunday: date) -> tuple | None:
    """Снимок диапазона и назначений одной утверждённой недели с заменами."""
    plan = registry.get_schedule_plan(service_id, sunday.strftime("%Y-%m"))
    window = _approved_range_window(plan, sunday)
    if window is None:
        return None
    people = registry.readiness_people(service_id)
    assignments = _effective_plan_assignments(
        registry, plan, people, source_sunday=sunday.isoformat(),
    )
    return (*window, assignments)


def range_role_accounts(registry, service_id, sunday, task):
    """Keep account identities by source week and period, even when two windows overlap."""
    day = sunday.isoformat()
    plan = registry.get_schedule_plan(service_id, day[:7])
    if not plan or task not in (plan.get("approved") or {}).get(day, {}):
        raise ValueError("Утверждённый диапазон изменился.")
    people = registry.readiness_people(service_id)
    by_key = {person["key"]: person for person in people}
    fixed = plan["approved_fixed_days"].get(day, {}).get(task, {})
    result = {}
    for is_fixed in (True, False):
        keys = [key for key in plan["approved"][day][task] if (key in fixed) == is_fixed]
        if not keys:
            continue
        sources = [by_key.get(key, {}).get("name", assignment_name(key)) for key in keys]
        substitutes = {}
        assignments = _effective_plan_assignments(
            registry, {**plan, "approved": {day: {task: keys}}}, people, keyed=True,
            source_sunday=day, replacement_sources={task: sources}, replacement_people=substitutes,
        )
        for moment, tasks in assignments.items():
            for key in tasks.get(task, ()):
                person = substitutes.get(key) or by_key.get(key, {})
                name = person.get("name") or assignment_name(key)
                result.setdefault((moment, is_fixed, name), []).append(person.get("telegram_id"))
    return result


def range_assignment_roles(
    registry, service_id: str, sunday: date, snapshot: tuple,
) -> dict[tuple[date, str], tuple[bool, ...]]:
    """Fixed and flexible roles by actual date and name, including replacements."""
    task = snapshot[1]
    plan = registry.get_schedule_plan(service_id, sunday.strftime("%Y-%m"))
    fixed = (
        (plan or {}).get("approved_fixed_days", {})
        .get(sunday.isoformat(), {}).get(task, {})
    )
    fixed_names_by_day: dict[date, set[str]] = {}
    people = registry.readiness_people(service_id)
    names_by_key = _names(people)
    names_by_key.update(_names(_approved_identities(plan or {}, people)))
    for key, offset in fixed.items():
        if type(offset) is int:
            fixed_names_by_day.setdefault(
                sunday + timedelta(days=offset), set(),
            ).add(names_by_key.get(key, key))
    for fixed_day, names in fixed_names_by_day.items():
        for replacement in registry.list_replacements(
            service_id, fixed_day.isoformat(), source_sunday=sunday.isoformat(),
        ):
            if replacement["task"] == task and replacement["old_name"] in names:
                names.discard(replacement["old_name"])
                names.add(replacement["new_name"])
    # A fixed-day substitute may also be an independent flexible occupant of
    # the same date (e.g. a window's default day coincides with the fixed
    # day): resolve the flexible-only slots separately so both roles render.
    flexible_names_by_day: dict[date, set[str]] = {}
    fixed_keys = set(fixed)
    flexible_keys = [
        key for key in (plan or {}).get("approved", {})
        .get(sunday.isoformat(), {}).get(task, [])
        if key not in fixed_keys
    ]
    if flexible_keys:
        flexible_sources = {
            task: [
                names_by_key.get(key, key)
                for key in flexible_keys
            ],
        }
        flexible_plan = {
            **plan,
            "approved": {sunday.isoformat(): {task: flexible_keys}},
        }
        flexible_assignments = _effective_plan_assignments(
            registry, flexible_plan, people,
            source_sunday=sunday.isoformat(),
            replacement_sources=flexible_sources,
        )
        for event_date, tasks in flexible_assignments.items():
            names = tasks.get(task)
            if names:
                flexible_names_by_day.setdefault(event_date, set()).update(names)
    roles = {}
    for actual_day, tasks in snapshot[2].items():
        for name in tasks.get(task, ()):
            fixed_day = name in fixed_names_by_day.get(actual_day, set())
            flexible_day = name in flexible_names_by_day.get(actual_day, set())
            roles[actual_day, name] = (True, False) if fixed_day and flexible_day else (fixed_day,)
    return roles


@dataclass(frozen=True)
class _RangeEntry:
    sunday: date
    displayed_day: date
    lines: list[str]
    assignment_days: tuple[date, ...] = ()


def _range_source(plan, people, shown_tasks, *, draft):
    source = {
        **plan,
        "slots": plan["slots"] if draft else plan["approved"],
        "tasks": shown_tasks,
        "days": (plan.get("days") if draft else plan.get("approved_days")) or {},
    }
    fixed = approved_fixed_days(source, people) if draft else plan.get("approved_fixed_days") or {}
    if not draft and not fixed and source["days"]:
        fixed = approved_fixed_days(source, [])
    return source, fixed


def _range_overview_entries(
    registry, plan: dict, people: list[dict], shown_tasks: list[dict], *,
    draft: bool, bounds: tuple[date, date] | None = None, connection=None,
    empty: str = "⚠️ никого", show_shortage: bool = True,
    overview_warnings: dict[tuple[date, str], set[str]] | None = None,
    emitted_note_days: set[str] | None = None,
) -> Iterator[_RangeEntry]:
    """Yield the source Sunday, displayed start date and lines for text and PNG."""
    task = shown_tasks[0]["name"]
    window = tuple(shown_tasks[0]["window"])
    source_plan, fixed = _range_source(plan, people, shown_tasks, draft=draft)
    source_people_by_key = {person["key"]: person for person in people}
    one_off = {} if draft else approved_assignment_people(plan, people)
    if emitted_note_days is None:
        emitted_note_days = set()
    for sunday in plan["dates"]:
        source_day = date.fromisoformat(sunday)
        if sunday in shown_tasks[0].get("skip_dates", ()):
            if bounds is None or bounds[0] <= source_day <= bounds[1]:
                yield _RangeEntry(source_day, source_day, [
                    f"🗓 {_short(sunday)}", "Нет",
                    *_note_lines(plan.get("schedule_notes"), sunday, emitted=emitted_note_days),
                ])
            continue
        start, end = (
            source_day + timedelta(days=window[0]),
            source_day + timedelta(days=window[1]),
        )
        people_by_key = {
            person["key"]: {**person, "day_offset": None}
            for person in people
        }
        explicit = fixed.get(sunday, {}).get(task, {})
        keys: list[str] = []
        days = {}
        represented: dict[date, set[tuple]] = {}
        rendered_keys: dict[tuple, str] = {}
        moments = task_moments(
            source_plan, source_people_by_key, sunday, task,
            approved=not draft,
        )
        if bounds is not None:
            first, last = bounds
            if (end < first or start > last) and not any(
                original_key in explicit and first <= moment <= last
                for moment, original_key in moments
            ):
                continue
        if not draft:
            # Resolve the full team first. An individual period cannot tell
            # if a later link in a replacement chain now matches two people.
            replacement_people: dict[str, dict] = {}
            effective = _effective_plan_assignments(
                registry, plan, people, keyed=True, source_sunday=sunday,
                replacement_people=replacement_people, connection=connection,
                overview_warnings=overview_warnings,
            )
            people_by_key.update(replacement_people)
        for moment, original_key in moments:
            original_person = one_off.get((sunday, task, original_key)) or people_by_key.get(
                original_key,
                {"key": original_key, "name": assignment_name(original_key)},
            )
            replacements = [] if draft else registry.list_replacements(
                plan["service_id"], moment.isoformat(),
                source_sunday=sunday, connection=connection,
            )
            if overview_warnings and (moment, task) in overview_warnings:
                ignored = overview_warnings[moment, task]
                replacements = [row for row in replacements if row["old_name"] not in ignored]
            replacements = replacements_for_assignments(
                {task: [original_person["name"]]}, replacements,
            )
            final_names = apply_replacements(
                {task: [original_person["name"]]}, replacements,
            ).get(task, [])
            if len(final_names) != 1:
                raise ValueError(
                    "Не удалось определить участника после замены. "
                    "Проверьте замены в графике."
                )
            final_name = final_names[0]
            replacement_id = next(
                (
                    item.get("telegram_id")
                    for item in reversed(replacements)
                    if item["task"] == task
                    and item["new_name"] == final_name
                    and item.get("telegram_id")
                ),
                None,
            )
            replacement_id = current_roster_account(people, replacement_id)
            matches = [
                person for person in people
                if replacement_id
                and person.get("telegram_id") == replacement_id
            ]
            if not replacement_id and final_name == original_person["name"]:
                final_person = original_person
            else:
                if not replacement_id:
                    matches = [
                        person for person in people
                        if person["name"] == final_name
                        and task in person["tasks"]
                    ]
                if len(matches) > 1:
                    raise ValueError(
                        "Не удалось однозначно определить участника "
                        "после замены. Проверьте состав служения."
                    )
                final_person = (
                    matches[0] if matches else {
                        "key": final_name,
                        "name": final_name,
                        "telegram_id": replacement_id,
                        "username": "",
                    }
                )
            identity = (
                ("telegram", final_person["telegram_id"])
                if final_person.get("telegram_id")
                else ("key", final_person["key"])
            )
            offset = explicit.get(original_key)
            previous = rendered_keys.get((moment, identity))
            if previous is not None:
                # If both roles resolve to one person on this day, keep the full range.
                if offset is None:
                    days.pop(task_day_key(previous, task), None)
                continue
            key = f"\x1foverview:{sunday}:{task}:{len(keys)}"
            keys.append(key)
            people_by_key[key] = {
                **final_person, "key": key, "day_offset": None,
            }
            represented.setdefault(moment, set()).add(identity)
            rendered_keys[moment, identity] = key
            if offset is not None:
                days[task_day_key(str(key), task)] = offset
        if not draft:
            effective_people = {
                **source_people_by_key, **replacement_people,
            }
            for moment, assignments_on_day in effective.items():
                for person_key in assignments_on_day.get(task, []):
                    person = effective_people.get(
                        person_key, {"key": person_key, "name": assignment_name(person_key)},
                    )
                    identity = (
                        ("telegram", person["telegram_id"])
                        if person.get("telegram_id")
                        else ("key", person_key)
                    )
                    if identity in represented.get(moment, set()):
                        continue
                    represented.setdefault(moment, set()).add(identity)
                    key = f"\x1foverview:{sunday}:{task}:{len(keys)}"
                    keys.append(key)
                    people_by_key[key] = {
                        **person, "key": key, "day_offset": None,
                    }
                    days[task_day_key(key, task)] = (moment - source_day).days
        view_plan = {
            **plan, "tasks": shown_tasks,
            "slots": {sunday: {task: keys}},
            "days": {sunday: days},
        }
        names = {
            key: user_link(
                person.get("telegram_id") if overview_warnings is None or person.get("in_roster") else None,
                display_name(person),
            )
            for key, person in people_by_key.items()
            if key in keys
        }
        if plan["service_id"] == "office_cleaning":
            for moment, block in _cleaning_day_blocks(
                view_plan, sunday, people_by_key, lambda key, _: names.get(key, assignment_name(key)), empty,
                show_shortage=show_shortage,
            ):
                yield _RangeEntry(source_day, moment, block)
            continue
        assignment_days = _range_dates(source_day, shown_tasks[0], (
            specified_slot_offset(view_plan, people_by_key[key], sunday, task) for key in keys
        ))
        displayed = assignment_days[0] if len(keys) <= 1 else source_day
        lines = plan_day_lines(
            view_plan, sunday, people_by_key, names, window, lambda *_: "",
            empty=empty, show_shortage=show_shortage, emitted_note_days=emitted_note_days,
        )
        yield _RangeEntry(source_day, displayed, lines, assignment_days)


def _saved_roster_people(people, slots):
    """Resolve missing disambiguated keys by the original name and account only."""
    by_key = {person["key"]: person for person in people}
    roster_aliases = ServiceRegistry._former_roster_keys(people, slots)
    replacement_people = {}
    # Saved keys are also needed to follow a replacement by plain name.
    for day, tasks in slots.items():
        for task, keys in tasks.items():
            for key in keys:
                name, sep, suffix = key.rpartition(" · ")
                if key not in by_key and sep and (suffix.isdecimal() or suffix == "без Telegram"):
                    live = roster_aliases.get((day, task, key))
                    replacement_people[key] = by_key.get(live) or {"key": key, "name": name}
    return replacement_people


def _overview_assignments(registry, plan, people, draft, warnings):
    """Preserve roster keys until each assignment has its own display contact."""
    by_key = {person["key"]: person for person in people}
    replacement_people = {}
    editor_draft = draft and plan.get("editor_draft")
    tasks = plan["tasks"] if draft else plan.get("approved_tasks") or []
    for moment, current in _effective_plan_assignments(
        registry, plan, people, draft=draft, keyed=True, replacement_people=replacement_people,
        overview_warnings=warnings,
    ).items():
        for task, values in tasks_in_plan_order(current, tasks).items():
            resolved = {}
            for key in values:
                person = replacement_people.get(key) or by_key.get(key)
                if person:
                    key = person["key"]
                    if not person.get("in_roster"):
                        # An external substitute may share a task contact's name.
                        if key.startswith("\x1freplacement:"):
                            key = f"\x1fguest:{person['telegram_id']}"
                        person = {**person, "key": key, "telegram_id": None}
                elif editor_draft:
                    person = {"key": key, "name": assignment_name(key), "telegram_id": None}
                resolved[key] = person
            yield moment, task, resolved


def month_overview(
    registry, actor_id: int, service_id: str, month: date, *, include_load: bool = False,
) -> str:
    """Saved assignments by actual date; never load Excel or modify a plan."""
    first = month.replace(day=1)
    last = month_end(first.year, first.month)
    contacts = unambiguous_contacts(
        registry.list_responsible_contacts(actor_id, service_id)
    )
    people = registry.readiness_people(service_id)
    empty = phrase(registry.get_readiness_settings(service_id), "empty")
    display_names = registry.service_display_names(service_id)
    selected = registry.get_schedule_plan(service_id, first.strftime("%Y-%m"))
    if selected is None:
        status = (
            "⚪ Графика на выбранный месяц пока нет.\n"
            "Загрузите его с диска или создайте через «Опрос» / «Авто»."
        )
    elif selected["approved"] is None:
        status = "📝 Не утверждён.\nНапоминания по этому графику не отправляются."
    else:
        status = "✅ Утверждённый график с актуальными заменами."
        if selected.get("draft_changed", selected["dirty"]):
            status += "\nЕсть неутверждённые правки. Ниже действует прежний график."
        if selected.get("publication_stale"):
            status += "\nВ Telegram осталась предыдущая версия."
        if selected.get("approval_warnings"):
            status += "\n\n⚠️ При утверждении приняты предупреждения:\n" + "\n".join(
                selected["approval_warnings"]
            )
    assignments: dict[date, dict[str, list[str]]] = {}
    omissions: dict[date, set[str]] = {}
    range_entries: list[tuple[date, list[str]]] = []
    notes_by_day = _saved_schedule_notes(registry, service_id)
    emitted_note_days = set()
    warnings = {}
    load_people = {person["key"]: person for person in people}
    load: dict[str, set[date]] = {}
    cursor = (first - timedelta(days=7)).replace(day=1)
    while cursor <= last + timedelta(days=7):
        plan = registry.get_schedule_plan(service_id, cursor.strftime("%Y-%m"))
        draft = plan is not None and plan["approved"] is None
        if draft and cursor != first:
            plan = None
        if plan is not None:
            if draft:
                plan = draft_display(plan, people)
                selected = plan
            else:
                # The last published approval can still identify a former
                # one-off after the person qualified and later left the roster.
                plan = {**plan, "approved_one_off": _telegram_identities(plan, people)}
            plan = visible_schedule(registry, plan, notes_by_day=notes_by_day, working=draft)
            notes_by_day = plan.get("schedule_notes", notes_by_day)
            shown_tasks = plan["tasks"] if draft else plan.get("approved_tasks") or []
            ranged = len(shown_tasks) == 1 and "window" in shown_tasks[0]
            if not ranged:
                for role in shown_tasks:
                    for omitted_day in role.get("skip_dates", ()):
                        source = date.fromisoformat(omitted_day)
                        if first <= source <= last:
                            omissions.setdefault(source, set()).add(role["name"])
                            assignments.setdefault(source, {}).setdefault(role["name"], [])
            if not ranged and cursor == first and notes_by_day:
                # All tasks can move away from the source Sunday. Its note still belongs here.
                source = plan["slots"] if draft else plan["approved"]
                for key in source.keys() & notes_by_day.keys():
                    moment = date.fromisoformat(key)
                    if first <= moment <= last:
                        assignments.setdefault(moment, {})
            if ranged:
                range_entries.extend((entry.sunday, entry.lines) for entry in _range_overview_entries(
                    registry, plan, people, shown_tasks, draft=draft, bounds=(first, last),
                    overview_warnings=warnings, empty=empty, emitted_note_days=emitted_note_days,
                ))
                if not include_load:
                    cursor = (cursor + timedelta(days=32)).replace(day=1)
                    continue
            for moment, task, resolved in _overview_assignments(registry, plan, people, draft, warnings):
                if not first <= moment <= last:
                    continue
                if not ranged:
                    names = assignments.setdefault(moment, {}).setdefault(task, [])
                    names.extend(key for key in resolved if key not in names)
                for key, person in resolved.items():
                    if person:
                        # Like publication_text, link the saved roster identity
                        # even for a one-off duty. This is display-only, never
                        # a task contact for reminders.
                        contacts[task, key] = person
                        load_people[key] = person
                    if include_load:
                        load.setdefault(key, set()).add(moment)
        cursor = (cursor + timedelta(days=32)).replace(day=1)
    lines = [status]
    lines.extend(
        f"⚠️ {moment:%d.%m.%Y} · {task} — {_AMBIGUOUS_REPLACEMENT}"
        for moment, task in sorted(warnings) if first <= moment <= last
    )
    if assignments and selected is None:
        lines.append("Ниже — даты соседних утверждённых графиков, попавшие в этот месяц.")
    labels = _schedule_labels(registry.list_service_tasks(service_id))

    def shown_name(task: str, key: str) -> str:
        return person_label(task, key, contacts, display_names=display_names)

    sunday_only = not range_entries and all(day.weekday() == 6 for day in assignments)
    entries = []
    for day, current in assignments.items():
        block = actual_date_lines(
            service_id, day, day, current, shown_name, labels=labels,
            sunday_only=sunday_only, empty=empty, omitted=omissions.get(day, ()),
        )
        if current.keys() - omissions.get(day, set()) and not any(current.values()):
            block.append("Назначений нет.")
        block += _note_lines(notes_by_day, day.isoformat(), emitted=emitted_note_days)
        entries.append((day, block))
    for _, block in sorted(entries + range_entries, key=lambda entry: entry[0]):
        lines += ["", *block]
    if not assignments and not range_entries and selected is not None:
        lines += ["", "На этот месяц назначений нет."]
    if include_load:
        previous: dict[str, str] = {}
        history = registry.list_approved_schedule_plans(
            service_id, (last + timedelta(days=7)).strftime("%Y-%m"),
        )
        for plan in history:
            plan = {**plan, "approved_one_off": _telegram_identities(plan, people)}
            for moment, _, resolved in _overview_assignments(registry, plan, people, False, {}):
                if moment < first:
                    for key in resolved:
                        previous[key] = max(previous.get(key, ""), moment.isoformat())
        if selected and not any(plan["month"] < selected["month"] for plan in history):
            for key, day in _roster_history(selected, people).items():
                if day < first.isoformat():
                    previous[key] = max(previous.get(key, ""), day)
        lines += workload_lines(load, list(load_people.values()), previous)
    return "\n".join(lines)


def membership_calendar(db, service_id: str, month: str, *, draft=False, exclude_source=None, by_issue=None):
    """Use only the current heads and their verified owners, including the last link of a swap."""
    from .personal_delivery import delivery_chains

    first = date.fromisoformat(month + "-01")
    last = month_end(first.year, first.month)
    # A label in last_served_json cannot prove ownership. For migrated data
    # only a saved assignment or an identified substitute can provide history.
    dates = {}
    previous = {}
    chains = delivery_chains(db)
    rows = db.execute("""
        SELECT m.membership_id, IFNULL(r.event_date, a.starts_on) AS moment, h.kind,
               CASE WHEN r.replacement_id IS NULL THEN a.telegram_id
                    ELSE json_extract(r.source_json, '$.telegram_id') END,
               CAST(u.external_id AS INTEGER), a.issue_id
        FROM plans p JOIN plan_heads h USING(plan_id)
        JOIN assignments a ON a.service_id=p.service_id AND a.version_id=h.version_id
        LEFT JOIN replacements r ON r.replacement_id=(
            SELECT x.replacement_id FROM replacements x
            WHERE x.service_id=a.service_id AND x.version_id=a.version_id
              AND x.assignment_id=a.assignment_id AND x.issue_id=a.issue_id
              AND x.retired_by IS NULL AND x.historical=0 AND x.approval_revision<=x.revision
            ORDER BY x.revision DESC, x.created_at DESC, x.replacement_id DESC LIMIT 1
        )
        JOIN memberships m ON m.service_id=p.service_id AND m.state='active'
          AND m.user_id=IFNULL(r.new_user_id,a.user_id)
          AND (r.replacement_id IS NOT NULL OR m.membership_id=a.membership_id)
        LEFT JOIN user_accounts u ON u.user_id=m.user_id AND u.provider='telegram' AND u.valid_to IS NULL
        WHERE p.service_id=:service AND a.starts_on<=:last
          AND (:exclude IS NULL OR p.month<>:exclude)
          AND (h.kind='approved' OR (:draft AND p.month=:month AND h.kind='draft'))
          AND ((r.replacement_id IS NULL AND a.resolution='verified')
               OR (r.replacement_id IS NOT NULL AND r.review_reason IS NULL))
    """, {"service": service_id, "month": month, "draft": draft, "last": last.isoformat(),
          "exclude": exclude_source})
    for membership, raw, kind, saved, current, issue in rows:
        if saved is not None and saved not in chains.get(current, (current,)):
            continue
        day = date.fromisoformat(raw)
        if first <= day <= last:
            dates.setdefault(membership, set()).add(day)
            if by_issue is not None:
                by_issue.setdefault((membership, issue), set()).add(raw)
        elif day < first and kind == "approved":
            previous[membership] = max(previous.get(membership, day), day)
    return dates, previous


def member_month_assignments(registry, service_id: str, month: date, people: list[dict], *, connection=None):
    """Фактические дни и последнее утверждённое служение до месяца."""
    if connection is None:
        with registry._connection(notify=False) as db:
            db.execute("BEGIN")
            return member_month_assignments(registry, service_id, month, people, connection=db)
    first = month.replace(day=1)
    last = month_end(first.year, first.month)
    selected = registry.get_schedule_plan(service_id, first.strftime("%Y-%m"), connection=connection)
    if registry._has_identity_projection(connection):
        dates, previous = membership_calendar(
            connection, service_id, first.strftime("%Y-%m"), draft=selected is not None and selected["approved"] is None,
        )
        # The Telegram summary still renders planner keys. Resolve those
        # only for verified current accounts, after computing the calendar.
        accounts = {p["telegram_id"]: p["key"] for p in people if p["in_roster"] and p["telegram_id"]}
        keys = {membership: accounts[int(account)] for membership, account in connection.execute(
            "SELECT membership_id,external_id FROM memberships JOIN user_accounts USING(user_id) "
            "WHERE service_id=? AND state='active' AND provider='telegram' AND valid_to IS NULL", (service_id,),
        ) if int(account) in accounts}
        # A roster member without an account has no account chain. Keep the
        # verified calendar only for the same active, still unlinked membership.
        unlinked = {p["membership_id"]: p["key"] for p in people
                    if p["in_roster"] and not p["telegram_id"] and p.get("membership_id")}
        if unlinked:
            for (mid,) in connection.execute(
                "SELECT membership_id FROM memberships m WHERE service_id=? AND state='active' "
                "AND NOT EXISTS (SELECT 1 FROM user_accounts a WHERE a.user_id=m.user_id "
                "AND a.provider='telegram' AND a.valid_to IS NULL)", (service_id,),
            ):
                if mid in unlinked:
                    keys[mid] = unlinked[mid]
        return selected, {keys[k]: v for k, v in dates.items() if k in keys}, {
            keys[k]: v for k, v in previous.items() if k in keys
        }
    history = registry.list_approved_schedule_plans(
        service_id, (last + timedelta(days=7)).strftime("%Y-%m"),
    )
    plans = [(plan, False) for plan in history]
    if selected is not None and selected["approved"] is None:
        selected = draft_display(selected, people)
        plans.append((selected, True))
    dates: dict[str, set[date]] = {}
    previous: dict[str, date] = {}
    for plan, draft in plans:
        slots = plan["slots"] if draft else plan["approved"]
        for sunday in slots:
            for moment, tasks in _effective_plan_assignments(
                registry, plan, people, draft=draft, keyed=True,
                source_sunday=sunday, replacement_people={}, connection=connection,
            ).items():
                for keys in tasks.values():
                    for key in keys:
                        if first <= moment <= last:
                            dates.setdefault(key, set()).add(moment)
                        elif not draft and moment < first:
                            previous[key] = max(previous.get(key, moment), moment)
    prior_year, prior_month = previous_month(first.year, first.month)
    has_previous_plan = any(
        plan["month"] == f"{prior_year:04d}-{prior_month:02d}"
        for plan in history
    )
    if selected and not has_previous_plan:
        for key, value in _roster_history(selected, people).items():
            moment = date.fromisoformat(value)
            if moment < first:
                previous[key] = max(previous.get(key, moment), moment)
    return selected, dates, previous


def excel_range_view(plan: dict, people: list[dict]) -> tuple[dict, list[dict]]:
    tasks = plan.get("approved_tasks") if plan.get("approved") is not None else None
    tasks = tasks or plan["tasks"]
    if len(tasks) != 1 or "window" not in tasks[0]:
        return plan, people
    if plan.get("approved") is None:
        return plan, people
    fixed = plan.get("approved_fixed_days") or {}
    days = {
        day: {
            task_day_key(key, task): offset
            for task, offsets in tasks_by_day.items()
            for key, offset in offsets.items()
        }
        for day, tasks_by_day in fixed.items()
    }
    return (
        {**plan, "tasks": tasks, "slots": plan["approved"], "days": days},
        [{**person, "day_offset": None} for person in people],
    )


def has_unresolved_range(plan: dict, people: list[dict]) -> bool:
    plan, people = excel_range_view(plan, people)
    if len(plan["tasks"]) != 1 or "window" not in plan["tasks"][0]:
        return False
    task = plan["tasks"][0]["name"]
    by_key = {person["key"]: person for person in people}
    return any(
        specified_slot_offset(plan, by_key.get(key) or {"key": key}, day, task)
        is None
        for day, tasks in plan["slots"].items()
        for key in tasks.get(task, ())
    )


def excel_rows(registry, plan: dict, people: list[dict]) -> list[list]:
    """Лист как в графике: строка заголовков колонок служения, затем блок
    каждой даты — дата в первой ячейке колонки, ниже назначения. Задача со
    своим днём (спевка) — блоком своей даты (среды), как в файле. У колонки
    со своей задачей («Слайды») — только её люди, остальные задачи — в
    основной колонке; у «задача | имя» следующий человек задачи — без
    повтора задачи."""
    if has_unresolved_range(plan, people):
        raise ValueError("Для выгрузки Excel необходимо указать точные даты.")
    plan, people = excel_range_view(plan, people)
    names = _names(people)
    columns = _columns(registry, plan["service_id"])
    own = {
        normalized_name(column.task): index
        for index, column in enumerate(columns) if column.task
    }
    main = next(
        (index for index, column in enumerate(columns) if not column.task), 0
    )
    starts, width = [], 0
    for column in columns:
        starts.append(width)
        width += 2 if column.layout == "pairs" else 1
    header = [""] * width
    for column, start in zip(columns, starts):
        header[start] = column.headers[0]
    rows: list[list] = [header]
    # Задача со своим днём (спевка — ср) — отдельным блоком своей даты, как
    # в файле; блоки по порядку дат. Дата другого месяца (среда перед
    # 01.11 — 28.10) — не на этом листе: она в тексте «Для Excel».
    by_key = {person["key"]: person for person in people}
    year, month = map(int, plan["month"].split("-"))
    blocks: dict[date, list[list[list]]] = {}
    for day in plan["dates"]:
        for task in display_tasks(plan):
            index = own.get(normalized_name(task["name"]), main)
            pairs = columns[index].layout == "pairs"
            if day in task.get("skip_dates", ()):
                cells = blocks.setdefault(date.fromisoformat(day), [[] for _ in columns])
                cells[index].append([task["name"], "Нет"] if pairs else ["Нет"])
                continue
            # Задача на дату может разойтись по дням (разовый день
            # человека): название задачи — у первого в каждом блоке.
            labelled: set[date] = set()
            for moment, key in task_moments(plan, by_key, day, task["name"]):
                if (moment.year, moment.month) != (year, month):
                    continue
                cells = blocks.setdefault(moment, [[] for _ in columns])
                label = "" if moment in labelled else task["name"]
                labelled.add(moment)
                name = names.get(key, assignment_name(key))
                cells[index].append([label, name] if pairs else [name])
        # Дата графика — блоком, даже если в неё никого.
        blocks.setdefault(date.fromisoformat(day), [[] for _ in columns])
    for moment in sorted(blocks):
        cells = blocks[moment]
        block = [[""] * width for _ in range(1 + max(map(len, cells)))]
        for index, start in enumerate(starts):
            block[0][start] = moment
            for offset, values in enumerate(cells[index], start=1):
                block[offset][start:start + len(values)] = values
        rows += block
    return rows


def has_sheet_columns(registry, service_id: str) -> bool:
    """У служения есть колонки на листе графика (иначе .xlsx не нужен)."""
    return any(
        item.id == service_id and item.columns
        for item in registry.service_catalog()
    )


def month_png(
    registry, service_id: str, month: date, *, schedule_source_key: str | None = None,
) -> bytes | None:
    """Render saved weeks, including assignments that cross a month boundary."""
    plan = registry.get_schedule_plan(service_id, month.strftime("%Y-%m"))
    if plan is None:
        return None
    return plan_png(registry, plan, schedule_source_key=schedule_source_key)


def plan_png(
    registry, plan: dict, *, working: bool = False, schedule_source_key: str | None = None,
) -> bytes:
    from .schedule_png import render_month_png
    from .schedule_style import load_schedule_style

    service_id = plan["service_id"]
    notes_by_day = _saved_schedule_notes(registry, service_id, source_key=schedule_source_key)

    notes_by_day = _display_notes(registry, plan, notes_by_day, source_key=schedule_source_key, working=working)

    def note_rows(moment: date, sunday: date, span: int):
        # Two Sunday blocks can share an actual assignment date.
        suffix = f" ({moment:%d.%m})" if moment != sunday else ""
        for label, value in notes_by_day.pop(moment.isoformat(), ()):
            note = f"* {label}{suffix}"
            yield [note, value or ""] if span == 2 else [" ".join(filter(None, (note, value)))]

    # PNG renders the same notes as individual cells, including for a range.
    plan = visible_schedule(registry, plan, inline_notes=False)
    year, month = map(int, plan["month"].split("-"))
    task_names = {task["name"] for task in registry.plan_tasks(service_id)}
    enabled_names = {normalized_name(name) for name in task_names}
    configured_columns = _columns(registry, service_id)
    columns = [
        column for column in configured_columns
        if not column.task or normalized_name(column.task) in enabled_names
    ] or configured_columns
    spans = [2 if column.layout == "pairs" else 1 for column in columns]
    primary = next((index for index, column in enumerate(columns) if not column.task), 0)
    task_columns = {
        normalized_name(column.task): index
        for index, column in enumerate(columns) if column.task
    }
    people = registry.readiness_people(service_id)
    display_names = registry.service_display_names(service_id)
    draft = working or plan["approved"] is None
    if draft:
        plan = draft_display(plan, people)
    slots = plan["slots"] if draft else plan["approved"]
    task_names.update(task for assignments in slots.values() for task in assignments)
    if len(task_names) == 1 and len(columns) == 1:
        spans[0] = 1
    shown_tasks = plan["tasks"] if draft else plan.get("approved_tasks") or plan["tasks"]
    office_single_task = service_id == "office_cleaning" and len(shown_tasks) == 1
    double_assignment_rows = len(task_names) == 1 or office_single_task
    title = month_title(year, month).upper()
    week_numbers = [] if office_single_task else None
    style_days = []
    row_days = []
    row_tasks = []
    sheet_month = date(year, month, 1)
    style_columns = columns
    if spans == [1] and columns[0].layout == "pairs" and not has_sheet_columns(registry, service_id):
        style_columns = [ScheduleColumn(columns[0].headers, "single")]
    if len(shown_tasks) == 1 and "window" in shown_tasks[0]:
        blocks = []
        task = shown_tasks[0]["name"]
        for entry in _range_overview_entries(
            registry, {**plan, "schedule_labels": set()}, people, shown_tasks, draft=draft,
        ):
            day, moment, lines = entry.sunday, entry.displayed_day, entry.lines
            moments = list(entry.assignment_days)
            rows = [[plain_text(line).strip().removeprefix("• ")] for line in lines[1:]]
            if _show_task_label(plan, task):
                rows.insert(0, [task])
                moments.insert(0, None)
            if service_id == "assembly":
                moments.extend([moment] * (len(rows) - len(moments)))
                tasks = [normalized_name(task)] * len(rows)
                # Insert after the last assignee for each day, keeping the
                # range heading and any shortage line in their original order.
                ends = {day: len(rows)}
                ends.update((value, index + 1) for index, value in enumerate(moments) if value is not None)
                for actual, index in sorted(ends.items(), key=lambda item: item[1], reverse=True):
                    notes = list(note_rows(actual, day, 1))
                    rows[index:index] = notes
                    moments[index:index] = [actual] * len(notes)
                    tasks[index:index] = [None] * len(notes)
                row_tasks.append([tasks])
            row_days.append([moments])
            style_days.append([moment])
            blocks.append(([lines[0].removeprefix("🗓 ")], rows))
            if week_numbers is not None:
                week_numbers.append(day.isocalendar().week)
        return render_month_png(
            title, [(columns[primary].headers[0].upper(), 1)], blocks,
            double_assignment_rows=True, fit_dates_on_one_line=True,
            week_numbers=week_numbers,
            styles=load_schedule_style(sheet_month, [style_columns[primary]]),
            style_days=style_days, row_days=row_days, row_tasks=row_tasks or None,
        )
    blocks = []
    person_names = _names(people)
    replacement_people: dict[str, dict] = {}

    def png_name(key: str) -> str:
        if key in replacement_people:
            return display_name(replacement_people[key])
        if _FORMER_SUFFIX in key:
            return assignment_name(key)
        name = person_names.get(key, assignment_name(key))
        return display_names.get(name, name)

    for day in sorted(slots):
        source_day = date.fromisoformat(day)
        assignments = _effective_plan_assignments(
            registry, plan, people, draft=draft, keyed=True, source_sunday=day,
            replacement_people=replacement_people,
        )
        omitted = {t["name"] for t in shown_tasks if day in t.get("skip_dates", ())}
        for name in omitted:
            assignments.setdefault(source_day, {})[name] = []
        if week_numbers is not None:
            for moment, tasks in sorted(assignments.items()):
                rows = []
                moments = []
                for task, values in tasks.items():
                    if _show_task_label(plan, task):
                        rows.append([task])
                        moments.append(None)
                    moments.extend([moment] * len(values))
                    if task in omitted:
                        rows.append(["Нет"])
                        moments.append(moment)
                    rows.extend([png_name(name)] for name in values)
                style_days.append([moment])
                row_days.append([moments])
                blocks.append(([_cleaning_date(moment)], rows or [[""]]))
                week_numbers.append(source_day.isocalendar().week)
            continue
        dates = [set() for _ in columns]
        dates[primary].add(source_day)
        for moment, tasks in assignments.items():
            for task in tasks:
                dates[task_columns.get(normalized_name(task), primary)].add(moment)
        cells = [[] for _ in columns]
        dates_by_column = [[] for _ in columns]
        row_days.append(dates_by_column)
        tasks_by_column = [[] for _ in columns]
        row_tasks.append(tasks_by_column)
        for moment in sorted(assignments.keys() | {source_day}):
            tasks = assignments.get(moment, {})
            for task in sort_tasks_for_display(tasks, service_id):
                index = task_columns.get(normalized_name(task), primary)
                names = ["Нет"] if task in omitted else [png_name(name) for name in tasks[task]]
                suffix = f" ({moment:%d.%m})" if moment != source_day else ""
                show_label = _show_task_label(plan, task)
                if spans[index] == 2:
                    label = task + suffix if show_label else suffix.strip()
                    cells[index].extend(
                        [label if offset == 0 else "", name]
                        for offset, name in enumerate(names or [""])
                    )
                else:
                    if index != primary:
                        suffix = f" ({moment:%d.%m})" if len(dates[index]) > 1 else ""
                    elif show_label:
                        cells[index].append([task])
                        dates_by_column[index].append(None)
                    cells[index].extend([name + suffix] for name in names)
                added = len(cells[index]) - len(dates_by_column[index])
                dates_by_column[index].extend([moment] * added)
                count = len(cells[index]) - len(tasks_by_column[index])
                tasks_by_column[index].extend([normalized_name(task)] * count)
            for row in note_rows(moment, source_day, spans[primary]):
                cells[primary].append(row)
                dates_by_column[primary].append(moment)
                tasks_by_column[primary].append(None)
        rows = [
            [
                value
                for column, span in zip(cells, spans)
                for value in (column[row] if row < len(column) else [""] * span)
            ]
            for row in range(max(1, max(map(len, cells))))
        ]
        date_labels = [
            "\n".join(_weekday_date(moment) for moment in sorted(days))
            for days in dates
        ]
        style_days.append([source_day if source_day in days or not days else min(days) for days in dates])
        blocks.append((date_labels, rows))
    headers = (
        [(columns[primary].headers[0].upper(), 1)]
        if office_single_task else
        [
            (
                column.headers[0].upper()
                if not column.task or _show_task_label(plan, column.task) else "",
                span,
            )
            for column, span in zip(columns, spans)
        ]
    )
    return render_month_png(
        title, headers, blocks, double_assignment_rows=double_assignment_rows,
        fit_dates_on_one_line=office_single_task,
        week_numbers=week_numbers,
        styles=load_schedule_style(
            sheet_month, style_columns, task_names={normalized_name(name) for name in task_names},
        ),
        style_days=style_days, row_days=row_days, row_tasks=row_tasks,
    )


def excel_text(registry, service: dict, plan: dict, people: list[dict]) -> str:
    year, month = map(int, plan["month"].split("-"))
    plan, people = excel_range_view(plan, people)
    names = _names(people)
    if len(plan["tasks"]) == 1 and "window" in plan["tasks"][0]:
        by_key = {person["key"]: person for person in people}
        lines = [
            f"📋 Для Excel · {service['name']} · лист "
            f"«{_schedule_sheet_name(date(year, month, 1))}»",
        ]
        for day in plan["dates"]:
            lines += ["", *plan_day_lines(
                plan, day, by_key, names, tuple(plan["tasks"][0]["window"]),
                lambda *_: "", empty="пусто",
            )]
        outside = [
            (moment, task["name"], names.get(key, assignment_name(key)))
            for day in plan["dates"]
            for task in display_tasks(plan)
            for moment, key in task_moments(plan, by_key, day, task["name"])
            if (moment.year, moment.month) != (year, month)
            and specified_slot_offset(
                plan, by_key.get(key) or {"key": key}, day, task["name"],
            ) is not None
        ]
        if has_unresolved_range(plan, people):
            lines += [
                "",
                "⚠️ Файл Excel не создан: для некоторых участников известен только "
                "диапазон, а не точная дата. Перенесите график вручную после уточнения дня.",
            ]
        elif not has_sheet_columns(registry, service["id"]):
            lines += ["", "У служения нет колонки на листе графика — только текст."]
        for moment, task, name in outside:
            lines += [
                f"⚠️ {_weekday_date(moment)} {task} — {name}: это лист "
                f"«{_schedule_sheet_name(moment)}», на листе этого месяца её нет."
            ]
        return "\n".join(lines)
    lines = [
        f"📋 Для Excel · {service['name']} · лист "
        f"«{_schedule_sheet_name(date(year, month, 1))}»",
        (
            "Файл ниже — те же назначения по колонкам служения, как на "
            "листе графика."
            if has_sheet_columns(registry, service["id"])
            else "У служения нет колонки на листе графика — только текст."
        ),
        "",
    ]
    own_days = task_days(plan)
    by_key = {person["key"]: person for person in people}
    outside = []
    for day in plan["dates"]:
        # Задача со своим днём — в строке своего воскресенья с фактическим
        # днём (на листе — блоком своей даты); разовый день человека — в
        # скобках у имени.
        parts = []
        for task in display_tasks(plan):
            if day in task.get("skip_dates", ()):
                parts.append("Нет" if implicit_plan(plan) else f"{task['name']} — Нет")
                continue
            moments = task_moments(plan, by_key, day, task["name"])
            usual = date.fromisoformat(day) + timedelta(
                days=own_days.get(task["name"], 0)
            )
            head = "" if implicit_plan(plan) else (
                f"{task['name']} ({_weekday_date(usual)}) — "
                if task["name"] in own_days else f"{task['name']} — "
            )
            parts.append(head + (", ".join(
                names.get(key, assignment_name(key)) + (
                    f" ({_weekday_date(moment)})" if moment != usual else ""
                )
                for moment, key in moments
            ) or "пусто"))
            # Своя дата задачи в другом месяце — на листе того месяца.
            outside += [
                (moment, task["name"], names.get(key, assignment_name(key)))
                for moment, key in moments
                if (moment.year, moment.month) != (year, month)
            ]
        lines.append(f"{_short(day)}: " + "; ".join(parts))
    for moment, task, name in outside:
        lines.append(
            f"⚠️ {_weekday_date(moment)} {task} — {name}: это лист "
            f"«{_schedule_sheet_name(moment)}», на листе этого месяца её нет."
        )
    return "\n".join(lines)


def excel_file(registry, service: dict, plan: dict, people: list[dict]) -> bytes:
    from openpyxl import Workbook

    year, month = map(int, plan["month"].split("-"))
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _schedule_sheet_name(date(year, month, 1))
    for row in excel_rows(registry, plan, people):
        sheet.append(row)
    for cells in sheet.iter_rows():
        for cell in cells:
            if isinstance(cell.value, date):
                cell.number_format = "DD.MM.YYYY"
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


async def _edit_publication(
    bot, chat_id: int, message_ids: list[int],
    chunks: list[str], on_edited: Callable[[], None],
) -> bool:
    """Правка закреплённой публикации (решение 17, 5б). False — не правится
    (удалена, другое число частей): нужна новая."""
    if not message_ids or len(chunks) != len(message_ids):
        return False
    for message_id, chunk in zip(message_ids, chunks):
        try:
            await bot.edit_message_text(
                chunk, chat_id=chat_id, message_id=message_id,
                parse_mode="HTML",
            )
        except TelegramBadRequest as exc:
            if "not modified" in str(exc).lower():
                continue
            return False
        except BaseException:
            on_edited()
            raise
        on_edited()
    return True


async def _edit_png_publication(
    bot, chat_id: int, message_ids: list[int], media: InputMediaPhoto | InputMediaDocument,
    continuation_chunks: list[str], on_edited: Callable[[], None],
) -> bool:
    if len(message_ids) != 1 + len(continuation_chunks):
        return False
    try:
        await bot.edit_message_media(
            chat_id=chat_id, message_id=message_ids[0],
            media=media,
        )
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            return False
    except BaseException:
        on_edited()
        raise
    else:
        on_edited()
    return not continuation_chunks or await _edit_publication(
        bot, chat_id, message_ids[1:], continuation_chunks, on_edited,
    )


def publication_in_current_chat(service: dict, plan: dict) -> bool:
    return bool(plan.get("message_ids")) and (
        plan.get("chat_id") == service.get("group_chat_id")
        and (plan_target_thread(plan) or None) == (service.get("group_thread_id") or None)
    )


def publication_policy(service: dict) -> tuple[str, str, bool]:
    return (
        service.get("schedule_publication_update", "edit"),
        service.get("schedule_publication_switch", "replace"),
        service.get("schedule_publication_show_changes", True),
    )


def current_publication_mode(service: dict, plan: dict) -> str | None:
    """Choose the format of an already posted schedule for an in-place update."""
    if plan["approved"] is None or publication_policy(service)[0] != "edit":
        return None
    publications = schedule_publications(plan)
    mode = next((
        mode for mode, reference in publications.items()
        if publication_in_current_chat(service, reference)
    ), None)
    if mode is not None and all(
        publication_in_current_chat(service, publications[choice])
        for choice in publication_modes(service, plan, mode, approved_only=False)
    ):
        return mode
    return None


PUBLICATION_FORMATS = ("text", "png")


def publication_modes(service: dict, plan: dict, mode: str, *, approved_only: bool) -> tuple[str, ...]:
    other = "png" if mode == "text" else "text"
    previous = schedule_publications(plan).get(other)
    if (
        publication_policy(service)[1] == "add"
        and previous
        and (
            not approved_only or plan.get("publication_stale") or plan.get("republish")
            or not publication_in_current_chat(service, previous)
        )
    ):
        return mode, other
    return (mode,)


def publication_edit_source(service: dict, plan: dict, mode: str) -> tuple[str, dict] | None:
    update, switch, _ = publication_policy(service)
    if update != "edit":
        return None
    publications = schedule_publications(plan)
    previous = publications.get(mode)
    if previous and publication_in_current_chat(service, previous):
        return mode, previous
    if switch == "replace" and mode == "png":
        text = publications.get("text")
        if text and publication_in_current_chat(service, text):
            return "text", text
    return None


def publication_preview_action(service: dict, plan: dict, modes: tuple[str, ...], *,
                               guarded: bool = False) -> str:
    update, switch, _ = publication_policy(service)
    if plan.get("moved"):
        if len(modes) > 1:
            return "Бот отправит текст и картинку в новое место."
        other = schedule_publications(plan).get("png" if modes[0] == "text" else "text")
        if switch == "replace" and other:
            if other["chat_id"] == service.get("group_chat_id"):
                return "Бот отправит выбранный формат в новое место и удалит прежнюю публикацию другого формата."
            return "Бот отправит выбранный формат в новый чат. Другой формат останется в прежнем чате."
        return "Бот отправит график в новое место."
    if len(modes) > 1:
        if guarded or update == "new":
            return "Бот отправит текст и картинку заново и удалит прежние сообщения."
        return "Обновятся текст и картинка."
    current = {
        fmt for fmt, ref in schedule_publications(plan).items()
        if publication_in_current_chat(service, ref)
    }
    if not current:
        return ""
    mode = modes[0]
    if switch == "add" and mode not in current:
        return "Прежний формат останется в чате, рядом появится второй."
    if guarded:
        return "Бот отправит новую версию отдельным сообщением, затем удалит заменённую публикацию."
    edit_source = publication_edit_source(service, plan, mode)
    if edit_source is not None:
        if edit_source[0] != mode:
            return "Бот заменит текст картинкой. Если обновить сообщение не удастся, картинка придёт отдельно."
        if switch == "replace" and current - {mode}:
            return "Обновится сообщение в чате. Бот удалит прежнюю публикацию в другом формате."
        return "Обновится сообщение в чате."
    return "После отправки бот удалит прежнюю публикацию графика."


def _publication_chat(service: dict) -> int | None:
    if not (service.get("group_chat_id") or service.get("max_chat_id")):
        raise ValueError("Чат служения не привязан — график не опубликован.")
    if not service.get("enabled", True):
        raise ValueError("Служение выключено — график не опубликован.")
    return service.get("group_chat_id")


def _max_plan_signature(slots, days, offsets, fixed_days, tasks) -> str:
    values = [
        {day: {task: sorted(keys) for task, keys in by_task.items()}
         for day, by_task in slots.items()},
        days, offsets, fixed_days,
        sorted((task["name"], task.get("day"), task.get("default_day"), task.get("window") or [],
                task.get("needed"), task.get("max"))
               for task in tasks),
    ]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def max_publication_title(service: dict, month: str, update: bool) -> str:
    year, number = map(int, month.split("-"))
    status = "обновлён" if update else "утверждён"
    return f"📅 {service['name'].upper()} · График на {month_title(year, number)} {status}"


def _keyed_schedule_assignments(registry, plan: dict, people: list[dict], *,
                                draft: bool = False, connection=None, with_replacements: bool = True) -> tuple:
    # Resolve exceptions and substitutions by identity first. Reducing the
    # list to names any earlier merges two different people called the same.
    substitutes = {}
    result = {}
    weeks = [None] if draft or not with_replacements else plan["approved"]
    for week in weeks:
        assignments = _effective_plan_assignments(
            registry, plan, people, draft=draft, keyed=True, source_sunday=week, connection=connection,
            replacement_people=substitutes, with_replacements=with_replacements,
        )
        for day, tasks in assignments.items():
            merged = result.setdefault(day.isoformat(), {})
            for task, keys in tasks.items():
                target = merged.setdefault(task, [])
                target.extend(key for key in keys if key not in target)
    return result, substitutes


def approval_assignment_changes(registry, current, draft, people):
    """Compare account identities on their actual dates, then label namesakes for the admin."""
    service_id = current["service_id"]
    display_names = registry.service_display_names(service_id)
    roster = {person["key"]: person for person in people}
    # Keep roster order even when the change runs in the opposite direction.
    labels = {person.get("telegram_id") or person["key"]: display_name(person) for person in people}

    def assignments(plan, *, with_replacements):
        result, substitutes = _keyed_schedule_assignments(registry, plan, people, with_replacements=with_replacements)
        for tasks in result.values():
            for keys in tasks.values():
                for index, key in enumerate(keys):
                    person = substitutes.get(key) or roster.get(key, {})
                    name = person.get("name") or assignment_name(key)
                    identity = person.get("telegram_id") or key
                    labels[identity] = display_names.get(name) or name
                    keys[index] = identity
        return result

    previous = assignments(current, with_replacements=True)
    # A Telegram edit can retain a plain key after a namesake joins. The
    # editor has already rebased its keys and an Excel import is independent.
    retained = [
        item for item in _approved_identities(draft, people)
        if item["key"] in draft["slots"].get(item["sunday"], {}).get(item["task"], ())
    ] if not draft.get("editor_draft") else []
    proposed = assignments(_draft_as_approved(draft, people, identities=retained), with_replacements=False)
    counts = Counter(labels.values())
    numbered = Counter()
    for identity, label in labels.items():
        if counts[label] > 1:
            numbered[label] += 1
            labels[identity] = f"{label} ({numbered[label]})"
    return plan_changes(previous, proposed, {}, show=labels.__getitem__, service_id=service_id)


def _max_schedule_assignments(registry, plan: dict, people: list[dict], *,
                              draft: bool = False, connection=None, with_replacements: bool = True) -> dict:
    result, substitutes = _keyed_schedule_assignments(
        registry, plan, people, draft=draft, connection=connection, with_replacements=with_replacements,
    )
    names = _names(people)
    names.update((key, person["name"]) for key, person in substitutes.items())
    for tasks in result.values():
        for task, keys in tasks.items():
            tasks[task] = [names.get(key, assignment_name(key)) for key in keys]
    roles = plan["tasks"] if draft else plan.get("approved_tasks") or []
    return {day: tasks_in_plan_order(tasks, roles) for day, tasks in result.items()}


def schedule_note_days(plan, actual_days, *, draft=False, task_headings=False, people=()):
    """Dates that can supply a note, including dates with no note yet."""
    if plan["service_id"] != "assembly":
        return None
    slots = plan["slots"] if draft else plan["approved"]
    tasks = plan["tasks"] if draft else plan.get("approved_tasks") or plan["tasks"]
    if len(tasks) == 1 and "window" in tasks[0]:
        # A range can start on a different day than its reminder event.
        task = tasks[0]
        _, fixed = _range_source(plan, people, tasks, draft=draft)
        days = set(slots)
        for day, assignments in slots.items():
            explicit = fixed.get(day, {}).get(task["name"], {})
            dates = _range_dates(date.fromisoformat(day), task, (
                explicit.get(key, task.get("day")) for key in assignments.get(task["name"], ())
            ))
            days.update(moment.isoformat() for moment in dates)
        return sorted(days)
    days = set(slots) | set(actual_days)
    for day, assignments in slots.items():
        for task in tasks:
            # A vacant duty still has a row. A moved duty retains the
            # configured heading only in a weekly text grouped by task.
            if assignments.get(task["name"]) and (not task_headings or task.get("window")):
                continue
            offset = task.get("day") if task.get("day") is not None else task.get("default_day")
            if task.get("window"):
                offset = task["window"][0]
            if offset:
                days.add((date.fromisoformat(day) + timedelta(days=offset)).isoformat())
    return sorted(days)


def _telegram_note_days(registry, plan, people, modes, *, draft):
    """Freeze each format's visible dates before the first Telegram send."""
    shown = visible_schedule(registry, plan, inline_notes=False)
    snapshot = _draft_as_approved(shown, people) if draft else shown
    actual = {event.event_date.isoformat() for event in plan_events(snapshot, people)}
    return {
        fmt: schedule_note_days(shown, actual, draft=draft, task_headings=fmt == "text", people=people)
        for fmt in modes
    }


def max_assignment_body(service_id, assignments, names, *, schedule_labels=None, empty="—",
                        notes_by_day=None, source_days=(), source_tasks=()):
    # Notes and omitted tasks belong to the message, never to assignment events.
    note_days = set(source_days) & (notes_by_day or {}).keys()
    omitted = {}
    for task in source_tasks:
        for day in task.get("skip_dates", ()):
            if day in source_days:
                omitted.setdefault(day, {})[task["name"]] = []
    days = [(date.fromisoformat(day), {**omitted.get(day, {}), **assignments.get(day, {})})
            for day in sorted(assignments.keys() | note_days | omitted.keys())]
    sunday_only = all(day.weekday() == 6 for day, _ in days)
    return "\n\n".join(
        "\n".join(actual_date_lines(
            service_id, day, day, tasks, lambda _, name: names.get(name) or name,
            labels=schedule_labels, sunday_only=sunday_only, empty=empty,
            notes_by_day=notes_by_day, omitted=omitted.get(day.isoformat(), ()),
        ))
        for day, tasks in days
    )


def max_text_signature(version, text):
    return version + ":text:" + hashlib.sha256(text.strip().encode()).hexdigest()


def max_publication_payload(
    registry, service, month, assignments, previous, *,
    settings, text=None, fallback_changes=(), updated=False, extra_text="", preview_title=None, footer="",
):
    from .max_api import schedule_message_parts

    service_id = service["id"]
    published = previous is not None
    baseline = previous["assignments"] if published else None
    update = (updated or bool(previous and previous.get("queued", True))) and service.get(
        "schedule_publication_show_changes", True,
    )
    if preview_title is not None:
        title = preview_title
    elif settings.get("plan_update_template" if update else "plan_title_template"):
        title = publication_title(service, month, update, settings, extra_text=extra_text)
    else:
        title = _with_publication_notes(
            max_publication_title(service, month, update), common_message(service, month, settings), extra_text,
        )
    names = registry.service_display_names(service_id)
    if text is None:
        notes_by_day = _saved_schedule_notes(registry, service_id)
        plan = registry.get_schedule_plan(service_id, month)
        if plan:
            plan = visible_schedule(registry, plan, notes_by_day=notes_by_day)
            notes_by_day = plan.get("schedule_notes", notes_by_day)
        text = max_assignment_body(
            service_id, assignments, names,
            schedule_labels=_schedule_labels(registry.list_service_tasks(service_id)),
            empty=phrase(settings, "empty"),
            notes_by_day=notes_by_day, source_days=(plan or {}).get("approved") or (),
            source_tasks=(plan or {}).get("approved_tasks") or (),
        )
    if service.get("schedule_publication_show_changes", True):
        changes = (
            plan_changes(
                baseline, assignments, names, phrase(settings, "nobody"), service_id=service_id,
            ) if baseline is not None else fallback_changes
        )
        if changes:
            text += "\n\n" + phrase(settings, "changes") + "\n" + "\n".join(changes)
    if footer:
        text += "\n\n" + footer
    return schedule_message_parts(title + "\n\n" + text.strip())


def render_max_replacement(registry, service_id: str, replacement: dict) -> list[str]:
    day = date.fromisoformat(replacement["event_date"])
    change = (
        f"• {day:%d.%m.%Y} «{replacement['task']}»: "
        f"{replacement['old_name']} → {replacement['new_name']}"
    )
    return max_publication_payload(
        registry, registry.get_service(service_id), replacement["month"],
        replacement["assignments"], replacement["previous"],
        settings=registry.get_readiness_settings(service_id), text=replacement.get("text"),
        fallback_changes=[change], updated=True,
    )


def max_approved_range_text(registry, plan, people, *, connection=None) -> str | None:
    tasks = plan.get("approved_tasks") or plan["tasks"]
    if len(tasks) != 1 or "window" not in tasks[0]:
        return None
    snapshot = {**plan, "dates": sorted(plan["approved"])}
    settings = registry.get_readiness_settings(plan["service_id"], connection=connection)
    return "\n\n".join(
        "\n".join(entry.lines)
        for entry in _range_overview_entries(
            registry, snapshot, people, tasks, draft=False, connection=connection,
            empty=phrase(settings, "empty"), show_shortage=False,
        )
    )


def max_schedule_version(
    registry, plan, people, *, draft=False, connection=None, previous_signature=None,
):
    assignments = _max_schedule_assignments(
        registry, plan, people, draft=draft, connection=connection,
    )
    tasks = plan["tasks"] if draft else plan.get("approved_tasks") or plan["tasks"]
    fixed_days = (
        approved_fixed_days(plan, people) if draft else plan.get("approved_fixed_days") or {}
    )
    canonical = {
        day: {task: sorted(names) for task, names in tasks.items()}
        for day, tasks in assignments.items()
    }
    task_format = {
        task["name"]: {key: task.get(key) for key in ("window", "needed", "max", "default_day", "day")}
        for task in tasks
    }
    slots = plan["slots"] if draft else plan["approved"]
    by_week = {
        week: {task: sorted(keys) for task, keys in by_task.items()}
        for week, by_task in slots.items()
    }
    normalized_days = {week: tasks for week, tasks in fixed_days.items() if tasks}
    warnings = plan.get("approval_warnings") or []

    def digest(days, warnings=None):
        values = [canonical, task_format, days, by_week]
        if warnings is not None:
            values.append(warnings)
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    if previous_signature:
        previous_signature = previous_signature.partition(":")[0]
    if (
        not draft and previous_signature is not None
        and plan.get("max_legacy_warnings") == warnings
        and previous_signature == digest(fixed_days)
    ):
        return previous_signature, assignments
    return digest(normalized_days, warnings), assignments


def _max_publication(
    registry, service, plan, *, approved_only, same_approval, people, settings, modes, png_data, title,
    extra_text="", title_signature="", previewed=False, notes_by_day=None, extra_after=False, png_title=None,
):
    service_id, month = service["id"], plan["month"]
    previous = registry.max_schedule_publication(service_id, month)
    previous_signature = previous["signature"] if previous and previous["queued"] else None
    display_plan = visible_schedule(registry, plan, notes_by_day=notes_by_day)
    use_approved = approved_only or same_approval
    signature, assignments = max_schedule_version(
        registry, display_plan, people, draft=not use_approved,
        previous_signature=previous_signature,
    )
    common = common_message(service, month, settings)
    if common:
        signature += ":common:" + hashlib.sha256(common.encode()).hexdigest()
    image_part = 0
    if "png" in modes:
        signature += ":" + ",".join(modes) + ":" + hashlib.sha256(png_data).hexdigest()
    signature += title_signature
    parts = None
    task_headings = False
    if "text" in modes:
        text = None
        if not use_approved or assignments == _max_schedule_assignments(
            registry, display_plan, people, with_replacements=False,
        ):
            task_headings = True
            preview_service = {**service, "schedule_publication_show_changes": False}
            preview = (
                approved_publication_preview(registry, preview_service, plan, notes_by_day=notes_by_day)
                if use_approved else
                publication_text(preview_service, display_plan, people, window_of(registry, service_id), settings)
            )
            # MAX adds the complete heading with the common paragraph and one-off note separately.
            text = preview.removeprefix(publication_title(preview_service, month, False, settings))
        elif use_approved:
            text = max_approved_range_text(registry, display_plan, people)
        if text is None:
            names = registry.service_display_names(service_id)
            text = max_assignment_body(
                service_id, assignments, names,
                schedule_labels=display_plan["schedule_labels"], empty=phrase(settings, "empty"),
                notes_by_day=display_plan.get("schedule_notes"),
                source_days=display_plan["approved"] if use_approved else display_plan["slots"],
                source_tasks=(display_plan.get("approved_tasks") or ()) if use_approved else display_plan["tasks"],
            )
        signature = max_text_signature(signature, text)
        if signature != previous_signature:
            parts = max_publication_payload(
                registry, service, month, assignments, previous,
                text=text, settings=settings, updated=bool(plan.get("message_ids")),
                extra_text="" if extra_after else extra_text,
                preview_title=title if previewed else None, footer=extra_text if extra_after else "",
            )
    if signature != previous_signature and "png" in modes:
        from .max_api import message_parts

        captions = message_parts(png_title if png_title is not None else title)
        if "text" not in modes and previous and service.get("schedule_publication_show_changes", True):
            changes = plan_changes(
                previous["assignments"], assignments, registry.service_display_names(service_id),
                phrase(settings, "nobody"), service_id=service_id,
            )
            if changes:
                captions.extend(message_parts(phrase(settings, "changes") + "\n" + "\n".join(changes)))
        parts = parts or []
        image_part = len(parts) if modes[0] == "text" else 0
        parts[image_part:image_part] = captions
    return MaxSchedulePublication(
        service["max_chat_id"], signature, previous_signature, assignments, parts,
        image=png_data if "png" in modes else None, image_part=image_part,
        note_days=schedule_note_days(
            display_plan, assignments, draft=not use_approved, task_headings=task_headings, people=people,
        ),
    )


def approved_publication_preview(
    registry, service: dict, plan: dict | None, *, extra_text: str = "", people=None, notes_by_day=None,
    extra_after: bool = False,
) -> str:
    """Render the approved month without applying the working copy."""
    if plan is None or not plan.get("approved"):
        raise ValueError("Утверждённого графика за этот месяц нет. Сначала утвердите график.")
    _publication_chat(service)
    tasks = plan.get("approved_tasks") or plan["tasks"]
    known = {task["name"] for task in tasks}
    tasks = [*tasks, *({"name": name} for name in dict.fromkeys(
        name for slots in plan["approved"].values() for name in slots if name not in known
    ))]
    snapshot = {
        **plan, "slots": plan["approved"], "tasks": tasks,
        "dates": sorted(plan["approved"]), "days": plan.get("approved_days") or {},
        "republish": False,
    }
    if people is None:
        people = registry.readiness_people(service["id"])
    ranged = len(tasks) == 1 and "window" in tasks[0]
    offsets = plan.get("approved_fixed_days" if ranged else "approved_slot_days") or {}
    # Older approvals can contain exact dates only in approved_days.
    display_days = {} if ranged and offsets else {
        day: dict(days) for day, days in snapshot["days"].items()
    }
    for day, by_task in offsets.items():
        for task, by_person in by_task.items():
            for person, offset in by_person.items():
                original = slot_offset(snapshot, {"key": person}, day, task)
                if ranged or original != offset:
                    display_days.setdefault(day, {})[task_day_key(person, task)] = offset
    if ranged or offsets:
        people = [{**person, "day_offset": None} for person in people]
    people, baseline = _publication_view(plan, people, published_baseline(plan))
    snapshot["baseline"] = baseline
    text = publication_text(
        service, visible_schedule(registry, snapshot, notes_by_day=notes_by_day),
        people, window_of(registry, service["id"]),
        registry.get_readiness_settings(service["id"]),
        update=publication_is_update(registry, service, plan), display_days=display_days,
        extra_text="" if extra_after else extra_text,
    )
    return text + "\n\n" + extra_text.strip() if extra_after and extra_text.strip() else text


# Last resort when both SQLite and Telegram are unavailable. A retry in
# this process can move the IDs into the normal durable cleanup journal.
_unjournaled_fragments: set[tuple[str, str, str, int, int]] = set()


async def _remove_publication_references(bot, registry, service_id, references, logger, *, verify_current=True,
                                         current_chat_only=False):
    """Retry recorded fragments/retired posts, never current references."""
    remaining = []
    for reference in references:
        chat, message_id = reference["chat_id"], reference["message_id"]
        key = (str(registry.path.resolve()), service_id, reference["month"], chat, message_id)
        try:
            if current_chat_only and (registry.get_service(service_id) or {}).get("group_chat_id") != chat:
                continue  # Formerly bound chats are archives, not cleanup targets.
            if verify_current:
                current = registry.get_schedule_plan(service_id, reference["month"])
                if any(ref["chat_id"] == chat and message_id in ref["message_ids"]
                       for ref in schedule_publications(current or {}).values()):
                    _unjournaled_fragments.discard(key)
                    registry.complete_schedule_cleanup(service_id, chat, message_id)
                    continue
        except Exception:
            remaining.append(reference)
            logger.warning("Не удалось проверить ссылку очистки графика", exc_info=True)
            continue
        try:
            await bot.delete_message(chat, message_id)
        except TelegramBadRequest as exc:
            if "message to delete not found" not in str(exc).lower():
                remaining.append(reference)
                logger.warning("Не удалена часть неутверждённого графика: %s/%s", chat, message_id, exc_info=True)
                continue
        except Exception:
            remaining.append(reference)
            logger.warning("Не удалена часть неутверждённого графика: %s/%s", chat, message_id, exc_info=True)
            continue
        _unjournaled_fragments.discard(key)
        try:
            registry.complete_schedule_cleanup(service_id, chat, message_id)
        except Exception:
            remaining.append(reference)
            logger.warning("Не снята ссылка очистки графика: %s/%s", chat, message_id, exc_info=True)
    if remaining:
        raise PublishedNotSaved(
            f"Не завершена очистка неутверждённых частей графика: {remaining!r}", cleanup_pending=True,
        )


def _pending_publication_references(registry, service_id, month, logger, *, superseded=False):
    try:
        references = registry.list_schedule_cleanup(service_id, month=month, superseded=superseded)
    except Exception as exc:
        raise PublishedNotSaved("Не удалось прочитать очередь очистки графика", cleanup_pending=True) from exc
    if not superseded:
        scope = (str(registry.path.resolve()), service_id, month)
        recorded = {(row["chat_id"], row["message_id"]) for row in references}
        for key in sorted(_unjournaled_fragments):
            if key[:3] != scope:
                continue
            chat, message_id = key[3:]
            if (chat, message_id) not in recorded:
                references.append({"month": month, "chat_id": chat, "message_id": message_id})
                try:
                    registry.retain_schedule_cleanup(service_id, month, chat, [message_id])
                except Exception:
                    logger.warning("Не удалось восстановить журнал очистки графика", exc_info=True)
                    continue
            _unjournaled_fragments.discard(key)
    return references


async def _remove_pending_publications(bot, registry, service_id, month, logger, *, superseded=False):
    references = _pending_publication_references(registry, service_id, month, logger, superseded=superseded)
    await _remove_publication_references(
        bot, registry, service_id, references, logger, current_chat_only=superseded,
    )


async def cleanup_former_fragments(bot, registry, service_id, references, logger) -> bool:
    """Clean only the rejected IDs captured before this publication, outside the service lock."""
    try:
        await _remove_publication_references(bot, registry, service_id, references, logger)
    except PublishedNotSaved:
        logger.warning("Не завершена очистка фрагментов в прежнем чате")
        return False
    return True


_publication_serializers = {}


def _serialize_publications(function):
    @wraps(function)
    async def serialized(bot, registry, service, plan, *args, **kwargs):
        # An active attempt's journal must not be mistaken for crash recovery.
        key = (asyncio.get_running_loop(), str(registry.path.resolve()), service["id"], plan["month"])
        state = _publication_serializers.setdefault(key, {"lock": asyncio.Lock(), "users": 0})
        state["users"] += 1
        try:
            async with state["lock"]:
                return await function(bot, registry, service, plan, *args, **kwargs)
        finally:
            state["users"] -= 1
            if not state["users"]:
                _publication_serializers.pop(key, None)
    return serialized


@_serialize_publications
async def publish(
    bot, registry, service: dict, plan: dict, actor_id: int,
    logger: logging.Logger, text_limit: int, *,
    acknowledged_warnings: list[str] | None = None,
    approved_only: bool = False,
    extra_text: str = "",
    extra_after: bool = False,
    expected_text: str | None = None,
    png_data: bytes | None = None,
    expected_png_title: str | None = None,
    expected_notice: str | None = None,
    mode: str | None = None,
    expected_together: dict | None = None,
) -> dict:
    """«✅ Утвердить»: график в чат служения, затем отметка в базе.
    Первая публикация закрепляется; обновление правит закреплённую и
    отвечает на неё новыми изменениями (правка не уведомляет). Не
    правится — новая публикация, закреплённая. ValueError — публиковать
    некуда. В результате pinned=False — закрепить не удалось,
    unsent_notice — текст ответа с изменениями, который не ушёл."""
    if not approved_only and plan.get("programme_draft_json"):
        raise ValueError("Сначала утвердите мероприятия в редакторе графика.")
    extra_text = extra_text.strip() if approved_only else ""
    chat_id = _publication_chat(service)
    if not approved_only and isinstance(registry, ServiceRegistry):
        from .identity_plans import require_current_tasks
        with registry._connection() as db:
            if db.projected:
                require_current_tasks(db, service["id"], plan["month"],
                                      (task for tasks in plan["slots"].values() for task in tasks))
    max_chat_id = service.get("max_chat_id")
    expected_draft = None
    offsets = fixed_days = None
    if not approved_only:
        people = registry.readiness_people(service["id"])
        offsets = approved_slot_days(plan, people)
        fixed_days = approved_fixed_days(plan, people)
        expected_draft = ScheduleDraftApproval(plan, offsets, fixed_days)
    retirement_pending = False
    rollback_failure = None
    former_fragments = []
    if chat_id is not None:
        try:
            references = _pending_publication_references(registry, service["id"], plan["month"], logger)
            # Keep former fragments for later even if the target cleanup fails.
            # Gate the original destination even if the binding changes and changes back.
            former_fragments = [row for row in references if row["chat_id"] != chat_id]
            await _remove_publication_references(
                bot, registry, service["id"], [row for row in references if row["chat_id"] == chat_id], logger,
            )
        except PublishedNotSaved as exc:
            # MAX preparation may have failed before any message was queued.
            # Block new Telegram posts while MAX builds its missing message.
            rollback_failure = exc
            if max_chat_id:
                logger.warning("Очистка Telegram не завершена, повторяем только MAX")
    if chat_id is not None and rollback_failure is None:
        try:
            await _remove_pending_publications(bot, registry, service["id"], plan["month"], logger, superseded=True)
        except PublishedNotSaved:
            retirement_pending = True
            logger.warning("Очистка прежней публикации остаётся в очереди; текущий график можно обновить")
    if expected_draft is not None:
        try:
            registry.check_schedule_draft(registry.get_schedule_plan(service["id"], plan["month"]), expected_draft)
        except StaleDraftRefresh as exc:
            if rollback_failure is not None:
                raise _stale_with_pending_cleanup(exc) from rollback_failure
            raise
    if rollback_failure is not None and not max_chat_id:
        raise rollback_failure
    max_client = getattr(registry, "max_client", None) if max_chat_id else None
    mode = mode or ("png" if png_data is not None else "text")
    modes = publication_modes(service, plan, mode, approved_only=approved_only)
    if extra_after and (not approved_only or mode != "text"):
        raise ValueError("Разовый текст после графика доступен для утверждённого графика в текстовом формате.")
    if "png" in modes and png_data is None:
        raise ValueError("Картинка графика изменилась. Откройте предпросмотр заново.")
    media = None
    continuation = ""
    settings = registry.get_readiness_settings(service["id"])
    _, switch, show_changes = publication_policy(service)
    update = publication_is_update(registry, service, plan) if approved_only else plan["approved"] is not None
    title = publication_title(service, plan["month"], update and show_changes, settings,
                              extra_text="" if extra_after else extra_text)
    png_title = title
    if png_data is not None:
        from .schedule_png import fits_telegram_photo

        if extra_after:
            png_title = publication_title(service, plan["month"], update and show_changes, settings, extra_text=extra_text)

        if len(png_data) > 50_000_000:
            raise ValueError("PNG превышает лимит Telegram в 50 МБ. Выберите отправку текстом.")
        if expected_png_title is not None and png_title != expected_png_title:
            raise ValueError("Заголовок изменился. Откройте предпросмотр заново.")
        caption, *rest = screen_text_chunks(plain_text(png_title), limit=1024)
        continuation = "\n".join(rest)
        media_type = InputMediaPhoto if fits_telegram_photo(png_data) else InputMediaDocument
        media = media_type(
            media=BufferedInputFile(png_data, filename=f"{service['id']}-{plan['month']}.png"),
            caption=caption, parse_mode=None,
        )
    people = registry.readiness_people(service["id"])
    saved_warnings = plan.get("approval_warnings") or []
    # Render both channels from the same revision and recheck it when saving their references.
    published_notes = _saved_schedule_notes(registry, service["id"])
    if approved_only:
        text = approved_publication_preview(
            registry, service, plan, extra_text=extra_text, extra_after=extra_after, people=people, notes_by_day=published_notes,
        )
    else:
        warnings = registry.validate_task_assignments(
            service["id"], plan["slots"], complete=True, month=plan["month"],
            days=plan.get("days"), acknowledged_warnings=acknowledged_warnings,
        )
        plan = {**plan, "approval_warnings": warnings}
        display_plan = visible_schedule(registry, plan, notes_by_day=published_notes)
        text = publication_text(
            service, display_plan, people, window_of(registry, service["id"]), settings,
        )
    if expected_text is not None and text != expected_text:
        raise ValueError("График изменился. Откройте предпросмотр заново.")
    if approved_only and expected_notice is not None and (
        not show_changes or expected_notice != approved_update_notice(registry, service, plan)
    ):
        raise ValueError("Уведомление изменилось. Откройте предпросмотр заново.")
    # Decide from the confirmed content before Telegram awaits or the baseline advances.
    covered_notice = (
        approved_only and expected_notice is not None and "text" in modes
        and approved_update_notice(registry, service, plan, replacement_text=text) is None
    )
    old_signature = signature = None
    if max_chat_id:
        if plan["approved"] is not None:
            old_signature = _max_plan_signature(
                plan["approved"], plan.get("approved_days") or {},
                plan.get("approved_slot_days") or {}, plan.get("approved_fixed_days") or {},
                plan.get("approved_tasks") or plan["tasks"],
            )
        signature = old_signature if approved_only else _max_plan_signature(
            plan["slots"], plan.get("days") or {}, offsets, fixed_days, plan["tasks"],
        )
    same_approval = (
        not approved_only and signature is not None and signature == old_signature
        and not plan.get("republish")
        and task_rules.dependency_rules(plan["tasks"]) == task_rules.dependency_rules(
            plan.get("approved_tasks") or [],
        )
        and warnings == saved_warnings
    )
    max_publication = None
    max_failed = False
    if max_chat_id:
        title_signature = _publication_title_signature(
            service, plan["month"], settings, extra_text, extra_after=extra_after,
        )
        try:
            max_publication = _max_publication(
                registry, service, plan, approved_only=approved_only, same_approval=same_approval,
                people=people,
                settings=settings, modes=modes, png_data=png_data, title=plain_text(title),
                png_title=plain_text(png_title),
                extra_text=extra_text, extra_after=extra_after, title_signature=title_signature,
                previewed=expected_text is not None,
                notes_by_day=published_notes,
            )
        except Exception:
            logger.exception("Не удалось подготовить график для MAX")
            max_failed = True
    thread_id = service.get("group_thread_id") or None
    old_publications = schedule_publications(plan)
    publications = {
        fmt: ref for fmt, ref in old_publications.items()
        if switch == "add"
        and publication_in_current_chat(service, ref)
    }
    edited_modes = set()
    sent = []
    edited_message = False
    chunks = {
        "text": render_screen_chunks(text, limit=text_limit),
        "png": render_screen_chunks(continuation, limit=text_limit) if continuation else [],
    }
    part_counts = {"text": len(chunks["text"]), "png": 1 + len(chunks["png"])}
    edit_sources = {}
    for fmt in modes:
        edit_source = publication_edit_source(service, plan, fmt)
        if edit_source is not None:
            source_format, reference = edit_source
            if expected_together is not None:
                # The exact Telegram payload (initial/update title, text, media)
                # is not persisted. A regenerated approval is not a safe rollback.
                # Keep the original untouched until the guarded save commits.
                continue
            if len(reference["message_ids"]) == part_counts[fmt]:
                edit_sources[fmt] = reference

    def note_edit(fmt) -> None:
        nonlocal edited_message
        edited_message = True

    async def cleanup_new_messages():
        references = [message.message_id for message in sent]
        if not references:
            return
        retained = True
        try:
            registry.retain_schedule_cleanup(service["id"], plan["month"], chat_id, references)
        except Exception:
            logger.exception("Не сохранены ссылки очистки графика %s/%s: %s", service["id"], chat_id, references)
            retained = False
            _unjournaled_fragments.update(
                (str(registry.path.resolve()), service["id"], plan["month"], chat_id, message_id)
                for message_id in references
            )
        # A rebind during send must not hide a failed rollback of this attempt.
        await _remove_publication_references(bot, registry, service["id"], [
            {"month": plan["month"], "chat_id": chat_id, "message_id": message_id}
            for message_id in references
        ], logger, verify_current=retained)

    async def undo_rejected_publication():
        try:
            await cleanup_new_messages()
        except PublishedNotSaved:
            try:
                registry.mark_schedule_publication_stale(service["id"], plan)
            except Exception:
                logger.exception("Не удалось отметить отклонённую публикацию графика")
            raise

    async def send_chunk(chat, body, *, send=bot.send_message, **kwargs):
        message = await send_to_service_group(
            send, chat, body, service, registry=registry, logger=logger, **kwargs,
        )
        sent.append(message)
        # No await between receiving an ID and retaining it for crash recovery.
        registry.retain_schedule_cleanup(service["id"], plan["month"], chat, [message.message_id])
        return message

    max_unchanged = bool(
        max_publication and max_publication.signature == max_publication.previous_signature
    )
    if max_unchanged and registry.max_schedule_delivery_failed(service["id"], plan["month"], max_chat_id):
        max_unchanged = False
    telegram_signature = None
    if signature is not None:
        # The heading and change notice depend on whether this is a retry.
        # Compare the schedule body and image actually selected for publication.
        if "text" in modes:
            # With default headings the old signature already covers the common paragraph.
            body = text.removeprefix(title).removeprefix("\n") if title_signature else text.partition("\n")[2]
        else:
            body = common_message(service, plan["month"], settings)
        image_digest = hashlib.sha256(png_data).hexdigest() if "png" in modes else ""
        telegram_signature = hashlib.sha256(json.dumps(
            [signature + title_signature, modes, body, image_digest], ensure_ascii=False,
        ).encode()).hexdigest()
    telegram_already_sent = bool(
        (same_approval or (
            approved_only and old_signature is not None
            and telegram_signature == plan.get("telegram_publication_signature")
            and mode == plan.get("publication_format")
            and max_chat_id is not None
            and (
                registry.max_schedule_delivery_failed(service["id"], plan["month"], max_chat_id)
                or registry.max_schedule_failed_after_telegram(service["id"], plan["month"], telegram_signature)
            )
        ))
        and telegram_signature == plan.get("telegram_publication_signature")
        and not plan.get("publication_stale")
        and all(publication_in_current_chat(service, old_publications.get(fmt, {})) for fmt in modes)
    )
    telegram_failed = rollback_failure is not None and not telegram_already_sent
    send_telegram = chat_id is not None and not telegram_already_sent and not telegram_failed
    if not (registry.is_super_admin(actor_id) or registry.is_service_admin(actor_id, service["id"])):
        raise PermissionError("Нет доступа к служению.")
    registry.check_together_revision(service["id"], expected_together)
    current_service = registry.get_service(service["id"])
    if current_service is None or any(
        (current_service.get(key) or None) != (service.get(key) or None)
        for key in ("group_chat_id", "group_thread_id", "enabled")
    ):
        raise ValueError("Чат или тема изменились. Откройте предпросмотр заново.")
    if rollback_failure is not None and current_service.get("max_chat_id") != max_chat_id:
        raise ValueError("Чат или тема изменились. Откройте предпросмотр заново.")
    telegram_note_days = (
        _telegram_note_days(registry, plan, people, modes, draft=not approved_only)
        if send_telegram and service["id"] == "assembly" else {}
    )
    try:
        # Upload replacements that are already known to be necessary before editing existing posts.
        for fmt in sorted(modes, key=edit_sources.__contains__) if send_telegram else ():
            reference = edit_sources.get(fmt)
            if reference is not None:
                ids = reference["message_ids"]
                edited = (
                    await _edit_publication(bot, chat_id, ids, chunks[fmt], lambda: note_edit(fmt))
                    if fmt == "text" else await _edit_png_publication(
                        bot, chat_id, ids, media, chunks[fmt], lambda: note_edit(fmt),
                    )
                )
                if edited:
                    publications[fmt] = {**reference, "message_ids": ids}
                    edited_modes.add(fmt)
                    continue
            begin = len(sent)
            if fmt == "text":
                await send_telegram_screen(send_chunk, chat_id, text, limit=text_limit)
            else:
                await send_chunk(
                    chat_id, media.media,
                    send=bot.send_photo if isinstance(media, InputMediaPhoto) else bot.send_document,
                    caption=media.caption, parse_mode=None,
                )
                if continuation:
                    await send_telegram_screen(send_chunk, chat_id, continuation, limit=text_limit)
            first = sent[begin]
            actual_thread = (
                getattr(first, "message_thread_id", None)
                if getattr(first, "is_topic_message", False) else None
            )
            current_thread = (registry.get_service(service["id"]) or {}).get("group_thread_id")
            target_thread = None if actual_thread is None and current_thread is None else thread_id
            publications[fmt] = {
                "message_ids": [message.message_id for message in sent[begin:]], "chat_id": chat_id,
                "thread_id": actual_thread, "target_thread_id": target_thread,
            }
    except BaseException as exc:
        stale_saved = False
        if edited_message and plan.get("message_ids"):
            try:
                stale_saved = registry.mark_schedule_publication_stale(service["id"], plan)
            except Exception:
                logger.exception("Не удалось отметить частично обновлённый график")
        try:
            await cleanup_new_messages()
        except PublishedNotSaved as cleanup_error:
            if not max_chat_id or not isinstance(exc, Exception):
                raise
            # The journal gates the next Telegram attempt. MAX can still
            # publish the approved schedule independently.
            rollback_failure = cleanup_error
            logger.warning("Не завершена очистка частей графика в Telegram", exc_info=True)
        sent.clear()
        if max_chat_id and isinstance(exc, Exception):
            logger.warning("График не отправлен в Telegram", exc_info=True)
            telegram_failed = True
            publications = old_publications
        elif edited_message and isinstance(exc, Exception):
            notice = "График в чате мог обновиться частично. Откройте предпросмотр и повторите отправку."
            if not stale_saved:
                notice += " Отметка о частичном обновлении не сохранилась."
            raise ValueError(notice) from exc
        else:
            raise

    telegram_sent = send_telegram and not telegram_failed
    primary = publications.get(mode) if telegram_sent else old_publications.get(plan.get("publication_format"))
    primary = primary or {}
    message_ids = primary.get("message_ids", [])
    published_thread = primary.get("thread_id")
    target_thread = primary.get("target_thread_id")
    if not telegram_sent:
        mode = plan.get("publication_format") or mode
    additional = next(
        ({**ref, "format": fmt} for fmt, ref in publications.items() if fmt != mode), None,
    )
    if not telegram_sent:
        additional = plan.get("additional_publication")
    # Изменения под графиком — от первой публикации месяца; смена дней
    # служения после неё помнится там же (republish сбросится).
    baseline = None
    if plan.get("baseline") is None:
        baseline = (
            {"slots": plan["slots"], "days": plan.get("days", {})}
            if plan["approved"] is None else published_baseline(plan)
        )
    if not approved_only and plan["approved"] is not None and plan.get("republish"):
        baseline = {
            **(baseline or plan["baseline"]), "days_changed": True,
        }

    if approved_only and telegram_sent:
        baseline = {**published_baseline(plan), "last_telegram": telegram_schedule_snapshot(plan, people)}
    if telegram_sent and telegram_note_days:
        # Switching formats may retain a post rendered with an older task catalog.
        baseline = baseline or published_baseline(plan)
        retained = {fmt: days for fmt, days in baseline.get("telegram_note_days", {}).items()
                    if fmt in publications}
        baseline = {**baseline, "telegram_note_days": {**retained, **telegram_note_days}}

    def committed_publication():
        # A save may commit and then fail in postcommit code. Never treat its
        # known approved Telegram IDs as rejected publication fragments.
        if not sent:
            return None
        current = registry.get_schedule_plan(service["id"], plan["month"])
        if current is None or current["approved"] != (plan["approved"] if approved_only else plan["slots"]):
            return None
        refs = {(ref["chat_id"], message_id)
                for ref in schedule_publications(current).values()
                for message_id in ref["message_ids"]}
        return current if all((chat_id, message.message_id) in refs for message in sent) else None

    for attempt in range(2):
        try:
            if approved_only or same_approval:
                result = registry.save_schedule_publication(
                    actor_id, service["id"], plan, chat_id=chat_id if telegram_sent else None, message_ids=message_ids,
                    baseline=baseline or published_baseline(plan),
                    thread_id=published_thread, target_thread_id=target_thread,
                    publication_format=mode, additional_publication=additional,
                    max_publication=max_publication,
                    max_preparation_failed_chat=max_chat_id if max_failed else None,
                    telegram_signature=telegram_signature,
                    published_notes=published_notes,
                    expected_draft=expected_draft,
                )
                break
            result = registry.approve_schedule_plan(
                actor_id, service["id"], plan["month"], plan["slots"],
                chat_id=chat_id if telegram_sent else primary.get("chat_id"),
                message_id=message_ids[0] if message_ids else None,
                message_ids=message_ids,
                baseline=baseline,
                thread_id=published_thread,
                target_thread_id=target_thread,
                updated_at=plan["updated_at"], days=plan.get("days", {}),
                served_offsets=served_offsets(plan, people),
                approved_slot_days=offsets,
                approved_fixed_days=fixed_days,
                acknowledged_warnings=warnings,
                publication_format=mode, additional_publication=additional,
                max_publication=max_publication, telegram_pending=telegram_failed,
                max_preparation_failed_chat=max_chat_id if max_failed else None,
                # Explicit publication can still recover an edited post that was removed.
                telegram_signature=telegram_signature if telegram_sent else None,
                published_notes=published_notes,
                expected_together=expected_together,
                expected_draft=expected_draft,
            )
            break
        except (StaleDraftRefresh, StaleTogetherConfirmation) as stale:
            if rollback_failure is not None:
                if isinstance(stale, StaleDraftRefresh):
                    raise _stale_with_pending_cleanup(stale) from rollback_failure
                raise rollback_failure
            try:
                result = committed_publication()
            except Exception as exc:
                # Unknown commit outcome: keep the posts and their durable
                # journal rather than risk deleting an approved publication.
                raise PublishedNotSaved(str(exc)) from exc
            if result is not None:
                break
            if edited_message:
                try:
                    registry.mark_schedule_publication_stale(service["id"], plan)
                except Exception:
                    logger.exception("Не удалось отметить отклонённую правку графика")
            try:
                await undo_rejected_publication()
            except PublishedNotSaved as cleanup_error:
                if isinstance(stale, StaleDraftRefresh):
                    raise _stale_with_pending_cleanup(stale) from cleanup_error
                raise
            raise
        except Exception as exc:  # noqa: BLE001
            try:
                result = committed_publication()
            except Exception:
                logger.warning("Не удалось уточнить результат сохранения публикации", exc_info=True)
                result = None
            if result is not None:
                break
            if attempt:
                # Повторное «Утвердить» опубликовало бы график второй раз;
                # прежняя публикация остаётся — в базе ещё её id.
                raise PublishedNotSaved(str(exc), cleanup_pending=rollback_failure is not None) from exc
            logger.warning("Утверждение графика не сохранено, повтор",
                           exc_info=True)
    pinned = True
    for fmt in modes if telegram_sent else ():
        try:
            await bot.pin_chat_message(
                chat_id, publications[fmt]["message_ids"][0], disable_notification=True,
            )
        except Exception:
            pinned = False
            logger.warning("График не закреплён", exc_info=True)

    cleanup_failed = retirement_pending
    if telegram_sent:
        try:
            await _remove_pending_publications(bot, registry, service["id"], plan["month"], logger, superseded=True)
            cleanup_failed = False
        except PublishedNotSaved:
            cleanup_failed = True
            try:
                for reference in registry.list_schedule_cleanup(service["id"], month=plan["month"], superseded=True):
                    current = registry.get_service(service["id"]) or {}
                    if current.get("group_chat_id") == reference["chat_id"]:
                        try:
                            await bot.unpin_chat_message(reference["chat_id"], message_id=reference["message_id"])
                        except Exception:
                            logger.info("Прежний график не откреплён", exc_info=True)
            except Exception:
                logger.warning("Не удалось прочитать очередь открепления прежних графиков", exc_info=True)

    unsent_notice = None
    if (telegram_sent and show_changes
            and (len(edited_modes) == len(modes)
                 or (approved_only and expected_notice is not None)
                 or (expected_together is not None and old_publications))):
        replacement_text = text if "text" in modes and "text" not in edited_modes else None
        if approved_only:
            notice = None if replacement_text is not None and covered_notice else expected_notice
        else:
            notice = update_notice(
                service, display_plan, people, settings, replacement_text=replacement_text,
            )
        if notice:
            try:
                await send_to_service_group(
                    lambda chat, body, **kwargs: send_telegram_screen(
                        bot.send_message, chat, body, limit=text_limit, **kwargs,
                    ),
                    chat_id, notice, {**service, "group_thread_id": published_thread},
                    logger=logger,
                    reply_parameters=ReplyParameters(
                        message_id=message_ids[0], allow_sending_without_reply=True,
                    ),
                )
            except Exception:
                logger.warning("Изменения графика не отправлены ответом", exc_info=True)
                unsent_notice = plain_text(notice)
    if result.get("max_queue_failed"):
        max_failed = True
        max_unchanged = False
    elif max_publication is not None:
        try:
            if max_client is not None:
                await max_client.deliver(registry, logger, service_id=service["id"])
            max_failed = registry.max_schedule_delivery_failed(
                service["id"], plan["month"], max_chat_id,
            )
        except Exception:
            logger.exception("Не удалось обработать доставку графика в MAX")
            max_failed = True
    result = {
        **result, "pinned": pinned, "unsent_notice": unsent_notice,
        "publication_cleanup_failed": cleanup_failed,
        "fragment_cleanup_failed": rollback_failure is not None,
        "former_fragments": former_fragments,
        "max_failed": max_failed, "telegram_failed": telegram_failed,
        "max_unchanged": max_unchanged,
        "max_sent": max_publication is not None and not max_failed and not max_unchanged,
        "telegram_sent": telegram_sent or telegram_already_sent,
    }
    if approved_only:
        result["publication_edited"] = mode in edited_modes
    return result


def excel_filled(events, service_id: str, year: int, month: int) -> bool:
    """В Excel на этот месяц у служения уже есть назначения."""
    first, last = date(year, month, 1), month_end(year, month)
    return any(
        event.service_id == service_id
        and first <= event.event_date <= last
        and any(
            item.name and not item.is_informational
            for item in event.assignments
        )
        for event in events
    )

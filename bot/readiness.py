"""Опрос готовности (этап 5.2–5.3).

Один Telegram-опрос на служение и месяц: варианты — фактические даты
с задачами или только даты, плюс «❌ Не смогу». Человек отвечает «когда свободен»,
на задачу его ставит распределение (`schedule_planner`) по его задачам
(«Списки» ∪ привязки в боте).

Расписание по умолчанию: понедельник последней полной недели месяца
(последнее воскресенье − 6 дней) в start_time, срок — через
duration_days в deadline_time; за remind_days до срока — личное
напоминание не ответившим; накануне запуска — превью админам.
"""
from __future__ import annotations

import asyncio
import logging
import time as time_module
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
)
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyParameters,
)

from .admin_report import fit_one_screen
from .group_send import send_to_service_group
from .month_summary import month_end, month_key, month_title, next_month
from .personal_delivery import poll_answers, poll_reminder_recipient
from .schedule_planner import Plan, PlanInput, build_plan
from .services import sort_tasks_for_display
from .task_rules import dependency_modes, dependent_tasks
from .service_registry import (  # noqa: F401 — шаблоны для экранов
    DEFAULT_READINESS_CHAT_REMINDER,
    DEFAULT_READINESS_CLOSED,
    DEFAULT_PLAN_TITLE,
    DEFAULT_PLAN_UPDATE_TITLE,
    READINESS_PHRASES,
    DEFAULT_READINESS_QUESTION,
    DEFAULT_READINESS_QUESTION_REVERSE,
    DEFAULT_READINESS_RANGE_QUESTION,
    DEFAULT_READINESS_INTRO,
    DEFAULT_READINESS_INTRO_REVERSE,
    DEFAULT_READINESS_RANGE_INTRO,
    DEFAULT_READINESS_REMINDER,
    StaleDraftRefresh,
)
from .ui import send_telegram_screen, user_link, visible_units

MONTHS_IN = (
    "январе", "феврале", "марте", "апреле", "мае", "июне",
    "июле", "августе", "сентябре", "октябре", "ноябре", "декабре",
)


def month_sundays(year: int, month: int) -> list[date]:
    day = date(year, month, 1)
    day += timedelta(days=(6 - day.weekday()) % 7)
    result = []
    while day.month == month:
        result.append(day)
        day += timedelta(weeks=1)
    return result


def target_month(today: date) -> tuple[int, int]:
    """Опрос всегда о следующем месяце."""
    return next_month(today.year, today.month)


def launch_date(year: int, month: int) -> date:
    """Понедельник последней полной недели месяца перед (year, month)."""
    previous = date(year, month, 1) - timedelta(days=1)
    last_sunday = month_sundays(previous.year, previous.month)[-1]
    return last_sunday - timedelta(days=6)


def _at(day: date, clock: str, tz) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), tzinfo=tz)


def schedule(settings: dict, year: int, month: int, tz) -> tuple[datetime, datetime]:
    """(запуск, срок) автоматического опроса о месяце (year, month)."""
    start = launch_date(year, month)
    return (
        _at(start, settings["start_time"], tz),
        _at(
            start + timedelta(days=settings["duration_days"]),
            settings["deadline_time"], tz,
        ),
    )


def manual_deadline(now: datetime, settings: dict) -> datetime:
    """Срок опроса, запущенного вручную: через duration_days, но не позже
    конца текущего месяца — график нужен до начала месяца опроса. Меньше
    часа на ответы — запуск невозможен (ValueError)."""
    last = month_end(now.year, now.month)
    day = min(now.date() + timedelta(days=settings["duration_days"]), last)
    deadline = max(
        _at(day, settings["deadline_time"], now.tzinfo),
        now + timedelta(hours=1),
    )
    limit = datetime.combine(last, time.max, tzinfo=now.tzinfo)
    if deadline > limit:
        raise ValueError(
            "До начала месяца меньше часа — опрос не успеет пройти."
        )
    return deadline


def live_run(run: dict | None, now: datetime) -> bool:
    """Опрос идёт: открыт и срок ещё впереди (просроченный закроет
    ближайшая проверка)."""
    return bool(
        run and run.get("status") == "open" and run.get("deadline")
        and deadline_of(run) > now
    )


def preview_note(run: dict | None, settings: dict, year: int, month: int,
                 now: datetime) -> str:
    """Подсказка над предпросмотром: откуда месяц и срок."""
    title = month_title(year, month)
    tz = now.tzinfo
    if live_run(run, now):
        return f"Опрос на {title} идёт — срок как в нём."
    start, _ = schedule(settings, year, month, tz)
    if now < start:
        return (
            f"Опрос на {title} — срок как при автозапуске "
            f"{local_text(start, tz)}."
        )
    return (
        f"Опрос на {title}: время автозапуска ({local_text(start, tz)}) "
        "прошло — срок как при запуске вручную сейчас."
    )


def preview_deadline(run: dict | None, settings: dict, year: int, month: int,
                     now: datetime) -> datetime:
    """Срок для предпросмотра текстов: идущего опроса; иначе — по
    расписанию, если автозапуск ещё впереди; иначе — как при запуске
    вручную сейчас (прошедший срок в предпросмотре не показывается)."""
    if live_run(run, now):
        return deadline_of(run)
    start, deadline = schedule(settings, year, month, now.tzinfo)
    if now < start:
        return deadline
    try:
        return manual_deadline(now, settings)
    except ValueError:
        # Последний час месяца: запуск уже невозможен — для предпросмотра
        # срок через час, не в прошлом.
        return now + timedelta(hours=1)


def local_text(moment: datetime | str, tz) -> str:
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    return moment.astimezone(tz).strftime("%d.%m %H:%M")


UNAVAILABLE_ALL = "__no_available_dates__"
AVAILABLE_ALL = "__all_dates_available__"
OPTION_SEPARATOR = "\x1f"
AVAILABLE_ALL_LABEL = "✅ Смогу в любые даты"
ALLOCATION_MINIMUM_LOAD = 1
ALLOCATION_RESPONDENTS_FIRST = 2
ALLOCATION_PRIORITY_LABELS = {
    ALLOCATION_MINIMUM_LOAD: "минимум участий всей команды",
    ALLOCATION_RESPONDENTS_FIRST: "сначала ответившие, молчавшие — резерв",
}


def option_key(day: str, task: str | None = None) -> str:
    return day if task is None else f"{day}{OPTION_SEPARATOR}{task}"


def option_parts(key: str) -> tuple[str, str | None]:
    day, separator, task = key.partition(OPTION_SEPARATOR)
    return day, task if separator else None


def option_task(option: dict) -> str | None:
    if option.get("date_only"):
        return None
    return option.get("task") or (
        option["tasks"][0] if len(option.get("tasks", ())) == 1 else None
    )


def option_slots(option: dict) -> Iterator[tuple[date, str]]:
    task_weeks = option.get("task_weeks")
    if task_weeks is None:
        tasks = [option["task"]] if option.get("task") else option.get("tasks", ())
        task_weeks = {task: option.get("weeks", ()) for task in tasks}
    for task, weeks in task_weeks.items():
        for week in weeks:
            yield date.fromisoformat(week), task


def option_weeks(
    options: list[dict],
) -> tuple[dict[str, set[date]], dict[str, set[date]]]:
    """Map option keys and calendar dates to their weeks in the schedule."""
    by_option: dict[str, set[date]] = {}
    by_date: dict[str, set[date]] = {}
    for option in options:
        day = option["date"]
        task = option_task(option)
        weeks = {date.fromisoformat(value) for value in option.get("weeks", ())}
        by_option[option_key(day, task)] = weeks
        by_date.setdefault(day, set()).update(weeks)
    return by_option, by_date


def option_windows(options: list[dict]) -> dict[str, tuple[int, int]]:
    return {
        week: tuple(option["window"])
        for option in options if "window" in option
        for week in option.get("weeks", ())
    }


def answer_dates(
    option_ids, options, *, reverse_poll: bool = False,
    all_dates_option: bool | None = None,
) -> list[str] | None:
    """Варианты опроса → отмеченные даты; None — голос отозван."""
    chosen = list(option_ids or ())
    if not chosen:
        return None
    dates = [
        option_key(
            option["date"],
            option_task(option),
        ) if isinstance(option, dict) else option
        for option in options
    ]
    has_all_dates_option = (
        reverse_poll if all_dates_option is None else all_dates_option
    )
    available_index = len(dates) if has_all_dates_option else None
    unavailable_index = len(dates) + int(has_all_dates_option)
    has_date_choice = any(index < len(dates) for index in chosen)
    if unavailable_index in chosen and (
        has_all_dates_option or not has_date_choice
    ):
        return [UNAVAILABLE_ALL]
    if available_index is not None and available_index in chosen:
        return [AVAILABLE_ALL]
    return sorted(dates[index] for index in chosen if index < len(dates))


@dataclass
class Summary:
    """Состояние опроса: кто ответил, кто свободен, предварительный план."""

    people: list[dict]
    # Ключ человека (`key` из readiness_people) → свободные даты.
    answered: dict[str, list[str]] = field(default_factory=dict)
    # Реальная доступность после интерпретации режима опроса.
    available: dict[str, list[str]] = field(default_factory=dict)
    # Явные исключения; связка задач не может переопределять их.
    unavailable: dict[str, frozenset] = field(default_factory=dict)
    outside: list[dict] = field(default_factory=list)
    not_answered: list[dict] = field(default_factory=list)
    plan: Plan | None = None
    plan_input: PlanInput | None = None
    answer_times: dict[str, str] = field(default_factory=dict)
    together_notes: list[str] = field(default_factory=list)
    together_notes_checked: bool = False
    together_revision: str | None = None
    together_checked: bool = False
    free_count: dict[str, int] = field(default_factory=dict)
    # Служение без задач: в тексте люди сразу под датой.
    implicit: bool = False
    # Ключ → задачи, которые человек берёт в одну неделю (звук + спевка).
    bundles: dict = field(default_factory=dict)
    reverse_poll: bool = False
    date_options: bool = False
    range_slots: frozenset[tuple[str, str]] = frozenset()


def week_bundles(registry, service_id: str, people: list[dict] | None = None,
                 *, connection=None) -> dict[str, frozenset]:
    """Задачи «в одну неделю» по людям (ключ): личные (главнее) или
    отмеченные «🔗» у служения — из задач человека, от двух."""
    if people is None:
        people = registry.readiness_people(service_id, connection=connection)
    linked = {
        task["name"] for task in registry.list_service_tasks(service_id, connection=connection)
        if task["same_week"]
    }
    bundles = {}
    for person in people:
        own = person.get("week_tasks")
        chosen = frozenset(
            (linked if own is None else set(own)) & set(person["tasks"])
        )
        if len(chosen) > 1:
            bundles[person["key"]] = chosen
    return bundles


def slot_availability(available: dict[str, list[str]],
                      people: dict[str, dict], weeks: tuple[date, ...],
                      slot_dates: dict[tuple[date, str, str], date],
                      options: list[dict]) -> dict[str, frozenset]:
    """Translate poll answers into confirmed task service dates."""
    week_set = set(weeks)
    options_by_date: dict[str, set[tuple[date, str]]] = {}
    date_only = {option["date"] for option in options if option.get("date_only")}
    range_dates = {option["date"] for option in options if "window" in option}
    for option in options:
        day = option["date"]
        options_by_date.setdefault(day, set()).update(option_slots(option))

    result = {}
    for key, values in available.items():
        allowed: set[date | tuple[date, str]] = set()
        for value in values:
            day, task = option_parts(value)
            actual_date = date.fromisoformat(day)
            if task is not None:
                allowed.add((actual_date, task))
            elif day in date_only:
                for week, task_name in options_by_date.get(day, ()):
                    if (
                        task_name in people[key]["tasks"]
                        and (
                            day in range_dates
                            or slot_dates.get((week, task_name, key), week) == actual_date
                        )
                    ):
                        allowed.add((
                            slot_dates.get((week, task_name, key), week), task_name,
                        ))
            elif actual_date in week_set:
                for task_name in people[key]["tasks"]:
                    allowed.add((
                        slot_dates.get((actual_date, task_name, key), actual_date),
                        task_name,
                    ))
            else:
                matches = options_by_date.get(day, ())
                for week, task_name in matches:
                    if task_name in people[key]["tasks"]:
                        allowed.add((
                            slot_dates.get((week, task_name, key), actual_date),
                            task_name,
                        ))
                if not matches:
                    allowed.add(actual_date)
        result[key] = frozenset(allowed)
    return result


def _excluded_slot_availability(
    summary: Summary,
    people: dict[str, dict],
    weeks: tuple[date, ...],
    slot_dates: dict[tuple[date, str, str], date],
    options: list[dict],
) -> dict[str, frozenset]:
    if not summary.reverse_poll or not options:
        return {}
    excluded = {
        key: [
            value for value in marked
            if value not in (AVAILABLE_ALL, UNAVAILABLE_ALL)
        ]
        for key, marked in summary.answered.items()
    }
    excluded = {key: values for key, values in excluded.items() if values}
    result = slot_availability(excluded, people, weeks, slot_dates, options)
    # Исключённое окно запрещает все фактические дни, даже если они
    # также входят в соседнее выбранное окно.
    for key, marked in excluded.items():
        blocked = set(result.get(key, ()))
        for option in options:
            if "window" not in option:
                continue
            value = option_key(option["date"], option_task(option))
            if value not in marked and option["date"] not in marked:
                continue
            start, end = option["window"]
            for sunday, task in option_slots(option):
                if task in people[key]["tasks"]:
                    blocked.update((sunday + timedelta(days=offset), task)
                                   for offset in range(start, end + 1))
        result[key] = frozenset(blocked)
    return result


def summarize(registry, run: dict, *, with_plan: bool = True,
              last_served: dict[str, date] | None = None,
              assume_free: bool = False, catalog: list[dict] | None = None,
              settings: dict | None = None, with_together: bool = True,
              input_revision: str | None = None, input_revision_checked: bool = False,
              include_unqualified: bool = False, frozen_tasks: list[dict] | None = None) -> Summary:
    """last_served — последнее служение человека (ключ) в прошлом
    месяце: для интервала между служениями. assume_free — график без
    опроса: все из состава с задачами свободны во все даты.
    Для ручного редактора учитываем и ответы участников без допусков,
    сохраняя обычные правила при автоматическом распределении."""
    snapshot_method = getattr(registry, "together_revision", None)
    together_checked = bool(with_plan and with_together and snapshot_method is not None)
    revision = (input_revision if input_revision_checked else
                snapshot_method(run["service_id"], run["month"]) if together_checked else None)
    people = registry.readiness_people(run["service_id"])
    by_id = {
        person["telegram_id"]: person
        for person in people if person["telegram_id"]
    }
    summary = Summary(people=people, together_revision=revision, together_checked=together_checked)
    summary.bundles = week_bundles(registry, run["service_id"], people)
    summary.reverse_poll = bool(run.get("reverse_poll"))
    options = run.get("options") or []
    summary.date_options = bool(options)
    summary.range_slots = frozenset(
        (week.isoformat(), task)
        for option in options if "window" in option
        for week, task in option_slots(option)
    )
    option_week_map, date_week_map = option_weeks(options)
    option_dates = run_option_dates(run)
    options_by_date: dict[str, set[str]] = {}
    for key in option_dates:
        day, _ = option_parts(key)
        options_by_date.setdefault(day, set()).add(key)
    if assume_free:
        summary.answered = {
            person["key"]: list(option_dates)
            for person in people if person["tasks"]
        }
    for answer, person in (() if assume_free else poll_answers(registry, run, by_id)):
        if person is None or (not person["tasks"] and not (
            include_unqualified and not with_plan and person["in_roster"]
        )):
            # Без задач человека некуда поставить — админ распределяет
            # его по задачам сам, как ответившего вне состава.
            if person is not None:
                answer = {**answer, "full_name": person["name"]}
            summary.outside.append(answer)
            continue
        summary.answered[person["key"]] = answer["dates"]
        summary.answer_times[person["key"]] = answer.get("answered_at", "")
    all_dates = set(option_dates)
    for key, marked in summary.answered.items():
        if summary.reverse_poll:
            unavailable = set(marked)
            for value in marked:
                day, task = option_parts(value)
                if task is None:
                    unavailable.update(options_by_date.get(day, ()))
            available = (
                [] if UNAVAILABLE_ALL in marked
                else sorted(all_dates) if AVAILABLE_ALL in marked
                else sorted(all_dates - unavailable)
            )
        else:
            available = (
                [] if UNAVAILABLE_ALL in marked
                else sorted(all_dates) if AVAILABLE_ALL in marked
                else [
                    day for day in marked
                    if day not in (UNAVAILABLE_ALL, AVAILABLE_ALL)
                ]
            )
        summary.available[key] = available
    summary.not_answered = [
        person for person in people
        if person["tasks"] and person["key"] not in summary.answered
    ]
    summary.free_count = {
        day: sum(
            day in dates or option_parts(day)[0] in dates
            for dates in summary.available.values()
        )
        for day in option_dates
    }
    if with_plan:
        tasks = {person["key"]: person["tasks"] for person in people}
        # У служения без задач — одна задача с его названием.
        if catalog is None:
            catalog = registry.plan_tasks(run["service_id"])
        from . import task_calendar
        if frozen_tasks is None:
            catalog = task_calendar.apply(registry, run["service_id"], run["month"], catalog)
        else:
            omissions = {t["name"]: t.get("skip_dates", ()) for t in frozen_tasks}
            catalog = [{**t, "skip_dates": omissions.get(t["name"], run["dates"])} for t in catalog]
        summary.implicit = any(task["implicit"] for task in catalog)
        week_dates = frozenset(date.fromisoformat(day) for day in run["dates"])
        free = {}
        for name, dates in summary.available.items():
            if options:
                free[name] = frozenset(
                    week for day in dates
                    for week in (
                        option_week_map.get(day)
                        or date_week_map.get(option_parts(day)[0], ())
                    )
                )
            else:
                free[name] = frozenset(date.fromisoformat(day) for day in dates)
        # Не ответившие (и люди без Telegram) — по общей логике: свободны
        # во все даты. В приоритете 2 они остаются резервом после ответивших.
        silent = {person["key"] for person in summary.not_answered}
        free.update({name: week_dates for name in silent})
        # Лимит служений в месяц: личный главнее лимита служения.
        if settings is None:
            settings = registry.get_readiness_settings(run["service_id"])
        allocation_priority = (
            ALLOCATION_MINIMUM_LOAD if assume_free
            else settings["allocation_priority"]
        )
        by_person = {person["key"]: person for person in people}
        range_windows = option_windows(options)
        slot_dates = {}
        slot_windows = {}
        for sunday in week_dates:
            for task in catalog:
                for person in people:
                    if task["name"] not in person["tasks"]:
                        continue
                    window = range_windows.get(sunday.isoformat())
                    if window is None and assume_free and len(catalog) == 1:
                        window = (settings["day_from"], settings["day_to"])
                    if task["day"] is None and person["day_offset"] is None and window and window[0] != window[1]:
                        slot_windows[(sunday, task["name"], person["key"])] = (
                            sunday + timedelta(days=window[0]), sunday + timedelta(days=window[1]),
                        )
                    offset = task["day"]
                    if offset is None:
                        offset = person["day_offset"]
                    if offset is None:
                        offset = range_windows.get(
                            sunday.isoformat(), (settings["day_from"], settings["day_to"])
                        )[0]
                    slot_dates[(sunday, task["name"], person["key"])] = (
                        sunday + timedelta(days=offset)
                    )
        availability = slot_availability(
            summary.available, by_person, tuple(week_dates), slot_dates, options,
        ) if options else {}
        summary.unavailable = _excluded_slot_availability(
            summary, by_person, tuple(week_dates), slot_dates, options,
        )
        slot_dates, availability = _choose_window_dates(
            slot_dates, slot_windows, availability, summary.unavailable,
        )
        common = (
            (settings["month_min"], settings["month_max"])
            if settings["month_min"] or settings["month_max"] is not None
            else None
        )
        limits = {
            person["key"]: person.get("month_limit") or common
            for person in people
            if person.get("month_limit") or common
        }
        dependencies = dependent_tasks(catalog)
        last_duty = {}
        if dependencies:
            from .schedule_plan import _effective_plan_assignments

            previous = min(week_dates).replace(day=1) - timedelta(days=1)
            saved = registry.get_schedule_plan(
                run["service_id"], previous.strftime("%Y-%m"),
            )
            if saved and saved.get("approved") is not None:
                for day, assignments in _effective_plan_assignments(
                    registry, saved, people, keyed=True,
                ).items():
                    for duty in dependencies:
                        for key in assignments.get(duty, []):
                            last_duty[key] = max(last_duty.get(key, date.min), day)
        summary.plan_input = PlanInput(
            skipped=_skipped_slots(catalog),
            dates=tuple(sorted(week_dates)),
            needed={task["name"]: task["needed"] for task in catalog},
            extra={
                task["name"]: task["max"] - task["needed"] for task in catalog
            },
            task_difficulty={
                task["name"]: task.get("difficulty", 1) for task in catalog
            },
            free=free,
            tasks={name: frozenset(tasks[name]) for name in free},
            availability=availability,
            unavailable=summary.unavailable,
            slot_dates=slot_dates,
            slot_windows=slot_windows,
            reluctant=(
                frozenset(silent)
                if allocation_priority == ALLOCATION_RESPONDENTS_FIRST
                else frozenset()
            ),
            last_served=dict(last_served or {}),
            limits=limits,
            personal_limits=frozenset(
                person["key"] for person in people
                if person.get("month_limit") is not None
            ),
            bundles=summary.bundles,
            dependencies=dependencies,
            dependency_modes=dependency_modes(catalog),
            last_duty=last_duty,
            # Ответы — по времени ответа: кто раньше, тот первее при
            # конкуренции за дату (решение 16).
            answer_order={} if assume_free else {
                key: index for index, key in enumerate(summary.answered)
            },
        )
        summary.plan = build_plan(summary.plan_input)
        if with_together:
            from .member_together import reconcile
            reconcile(registry, run, summary)
    return summary


def _short(day: str) -> str:
    return date.fromisoformat(day).strftime("%d")


def outside_name(answer: dict) -> str:
    return answer["full_name"] or (
        f"@{answer['username']}" if answer["username"] else "Участник чата"
    )


def outside_answer_text(dates: list[str], reverse_poll: bool) -> str:
    if UNAVAILABLE_ALL in dates or not dates:
        return "не сможет"
    if AVAILABLE_ALL in dates:
        return "в любые даты"
    labels = []
    for value in dates:
        day, task = option_parts(value)
        labels.append(_short(day) + (f" — {task}" if task else ""))
    return ("недоступен: " if reverse_poll else "") + ", ".join(labels)


def progress_text(service_label: str, run: dict, summary: Summary, tz,
                  reminder: str | None = None,
                  forecast_text: str | None = None) -> str:
    """reminder — срок напоминания; forecast_text — общий рендер плана."""
    year, month = month_of(run)
    status = run["status"]
    if status == "open" and run.get("deadline"):
        status = f"до {local_text(run['deadline'], tz)}"
    elif status == "closed":
        status = "завершён"
    polled = [person for person in summary.people if person["tasks"]]
    lines = [
        f"📊 Ход опроса · {service_label} · {month_title(year, month)}",
        f"⏳ {status}",
    ]
    if reminder:
        lines.append(reminder)
    lines += [
        "",
        f"Ответили {len(summary.answered)} из {len(polled)}"
        + (f" · вне состава: {len(summary.outside)}" if summary.outside else ""),
        "",
        "Свободны:  " + " · ".join(
            f"{run_option_label(run, day)} — "
            f"{summary.free_count.get(day, 0)}"
            for day in run_option_dates(run)
        ),
    ]
    names = {person["key"]: person["name"] for person in summary.people}
    if summary.answered:
        lines += ["", "✅ Ответили: " + "; ".join(
            f"{names.get(key, key)} ("
            + (
                "в любые даты" if AVAILABLE_ALL in dates else
                "не сможет" if UNAVAILABLE_ALL in dates else
                ("недоступен: " if summary.reverse_poll and dates else "")
                + (", ".join(
                    run_option_label(run, day)
                    for day in dates
                    if day not in (UNAVAILABLE_ALL, AVAILABLE_ALL)
                ) or "не сможет")
            )
            + ")"
            for key, dates in summary.answered.items()
        )]
    for answer in summary.outside:
        days = outside_answer_text(answer["dates"], summary.reverse_poll)
        lines.append(
            f"⚪ Вне состава: {outside_name(answer)} ({days}) — нет задач, "
            "не распределяется"
        )
    without_telegram = [
        person["name"] for person in summary.not_answered
        if not person["telegram_id"]
    ]
    waiting = [
        person["name"] for person in summary.not_answered
        if person["telegram_id"]
    ]
    if waiting or without_telegram:
        lines += ["", "⏳ Не ответили: " + ", ".join(
            waiting + [f"{name} (без Telegram)" for name in without_telegram]
        )]
    notes = [note for note in summary.together_notes if not forecast_text or note not in forecast_text]
    if notes:
        lines += ["", *notes]
    if forecast_text:
        lines += ["", forecast_text]
    return "\n".join(lines)


def phrase(settings: dict | None, name: str) -> str:
    """Короткая фраза служения («📝 Тексты» → «🔤 Фразы») или встроенная."""
    own = ((settings or {}).get("phrases") or {}).get(name)
    return own or READINESS_PHRASES[name][0]


class _Values(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render_template(
    template: str, *, clean_empty_people_line: bool = True, **values: str,
) -> str:
    """Подстановка полей; встроенный текст очищается от пустой строки людей."""
    text = template.format_map(_Values(values))
    if not clean_empty_people_line:
        return text.strip()
    return "\n".join(
        line for line in text.splitlines() if line.strip() != "👥"
    ).strip()


WEEKDAYS_PLURAL = (
    "по понедельникам", "по вторникам", "по средам", "по четвергам",
    "по пятницам", "по субботам", "по воскресеньям",
)


def option_label(day: str, window: tuple[int, int] = (0, 0)) -> str:
    """Вариант опроса: дата воскресенья или окно дней служения
    («сб 31.10–пн 02.11»)."""
    sunday = date.fromisoformat(day)
    start, end = window
    if (start, end) == (0, 0):
        return sunday.strftime("%d.%m")
    weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")

    def short(moment: date) -> str:
        return f"{weekdays[moment.weekday()]} {moment:%d.%m}"

    return (
        f"{short(sunday + timedelta(days=start))}–"
        f"{short(sunday + timedelta(days=end))}"
    )


def uses_window_options(tasks: list[dict], settings: dict) -> bool:
    return (
        len(tasks) == 1 and tasks[0]["day"] is None
        and (settings["day_from"], settings["day_to"]) != (0, 0)
    )


POLL_FORMAT_LABELS = {
    "plain": "Только даты",
    "dates": "Даты + задачи",
    "tasks": "Даты и задачи отдельно",
}


def poll_format(settings: dict) -> str:
    if not settings.get("dates_only"):
        return "tasks"
    return "plain" if settings.get("hide_poll_task_names") else "dates"


def poll_options(registry, service_id: str, year: int, month: int,
                 *, validate_limit: bool = True) -> list[dict]:
    """Доступность по фактическим датам, с задачами или без них."""
    settings = registry.get_readiness_settings(service_id)
    from . import task_calendar
    tasks = task_calendar.apply(registry, service_id, month_key(year, month), registry.plan_tasks(service_id), launching=True)
    people = registry.readiness_people(service_id)
    window = (settings["day_from"], settings["day_to"])
    if uses_window_options(tasks, settings):
        task = tasks[0]["name"]
        weekdays = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
        items = []
        if any(task in person["tasks"] for person in people):
            for sunday in month_sundays(year, month):
                if sunday.isoformat() in tasks[0].get("skip_dates", ()):
                    continue
                start = sunday + timedelta(days=window[0])
                end = sunday + timedelta(days=window[1])
                items.append({
                    "date": sunday.isoformat(), "date_only": True,
                    "tasks": [task], "weeks": [sunday.isoformat()],
                    "task_weeks": {task: [sunday.isoformat()]},
                    "window": list(window),
                    "label": (
                        f"{start:%d.%m} ({weekdays[start.weekday()]}) – "
                        f"{end:%d.%m} ({weekdays[end.weekday()]})"
                    ),
                })
        if validate_limit and len(items) + 2 > 12:
            raise ValueError(
                "Опрос не запущен: Telegram допускает не более 12 вариантов, "
                "а для выбранных дат задач их получилось больше."
            )
        return items
    by_day_task: dict[tuple[date, str], dict] = {}
    for sunday in month_sundays(year, month):
        for task in tasks:
            if sunday.isoformat() in task.get("skip_dates", ()):
                continue
            eligible = [
                person for person in people if task["name"] in person["tasks"]
            ]
            if not eligible:
                continue
            offsets = {
                task["day"] if task["day"] is not None
                else person["day_offset"] if person["day_offset"] is not None
                else settings["day_from"]
                for person in eligible
            }
            for offset in offsets:
                actual_day = sunday + timedelta(days=offset)
                item = by_day_task.setdefault((actual_day, task["name"]), {
                    "date": actual_day.isoformat(), "task": task["name"],
                    "weeks": [], "tasks": [task["name"]],
                })
                if sunday.isoformat() not in item["weeks"]:
                    item["weeks"].append(sunday.isoformat())
    items = list(by_day_task.values())
    mode = poll_format(settings)
    if mode != "tasks":
        by_day: dict[str, dict] = {}
        for item in items:
            grouped = by_day.setdefault(item["date"], {
                "date": item["date"], "date_only": True, "tasks": [], "weeks": [],
                "task_weeks": {},
            })
            grouped["task_weeks"][item["task"]] = item["weeks"]
            for field in ("tasks", "weeks"):
                for value in item[field]:
                    if value not in grouped[field]:
                        grouped[field].append(value)
        items = list(by_day.values())
        if mode == "plain":
            for item in items:
                item["hide_task_names"] = True
    result = []
    for item in sorted(items, key=lambda item: (item["date"], item.get("task", ""))):
        actual_day = date.fromisoformat(item["date"])
        label = (
            f"{actual_day:%d.%m}"
            if len(tasks) == 1 or item.get("hide_task_names")
            else f"{actual_day:%d.%m} — {', '.join(item['tasks'])}"
        )
        if item.get("date_only") and visible_units(label) > 100:
            prefix = f"{actual_day:%d.%m} — "
            included = []
            for task in item["tasks"]:
                candidate = prefix + ", ".join([*included, task]) + ", …"
                if visible_units(candidate) > 100:
                    break
                included.append(task)
            label = prefix + (", ".join(included) + ", " if included else "") + "…"
        elif visible_units(label) > 100:
            raise ValueError(
                f"Слишком длинное название задач для варианта опроса "
                f"{actual_day:%d.%m}."
            )
        result.append({**item, "label": label})
    if validate_limit and len(result) + 2 > 12:
        raise ValueError(
            "Опрос не запущен: Telegram допускает не более 12 вариантов, "
            "а для выбранных дат задач их получилось больше."
        )
    return result


def grouped_options_note(options: list[dict]) -> str:
    grouped = [
        item for item in options if item.get("date_only") and "window" not in item
    ]
    if not grouped:
        return ""
    if all(item.get("hide_task_names") for item in grouped):
        tasks = {task for item in grouped for task in item["tasks"]}
        return "Одна дата относится ко всем вашим задачам в этот день." if len(tasks) > 1 else ""
    if all(
        item["label"] == f"{date.fromisoformat(item['date']):%d.%m}"
        for item in grouped
    ):
        return ""
    lines = [
        "Одна дата относится ко всем вашим задачам в этот день.",
    ]
    shortened = [
        item for item in grouped
        if item["label"] != (
            f"{date.fromisoformat(item['date']):%d.%m} — " + ", ".join(item["tasks"])
        )
    ]
    if shortened:
        lines += [
            "", "Полный список задач для сокращённых вариантов:",
            *(f"{date.fromisoformat(item['date']):%d.%m} — "
              + ", ".join(item["tasks"]) for item in shortened),
        ]
    return "\n".join(lines)


def run_option_dates(run: dict) -> list[str]:
    """Ключи вариантов; старые опросы хранят только даты недель."""
    options = run.get("options") or []
    return [
        option_key(
            item["date"], option_task(item),
        )
        for item in options
    ] if options else list(run["dates"])


def run_option_label(run: dict, day: str) -> str:
    for option in run.get("options") or ():
        key = option_key(
            option["date"], option_task(option),
        )
        if key == day:
            return option.get("label") or option["date"]
    return option_label(option_parts(day)[0])


def own_days_note(people: list[dict], title: str | None = None) -> str:
    """Сноска к опросу: у кого свой день служения."""
    # Выбывшие из состава в сноску не попадают.
    people_with_own_days = [
        person
        for person in people
        if person["tasks"] and person.get("day_offset") is not None
        and person.get("in_roster", True)
    ]
    name_counts: dict[str, int] = {}
    for person in people_with_own_days:
        name_counts[person["name"]] = name_counts.get(person["name"], 0) + 1
    name_indexes: dict[str, int] = {}
    own = []
    for person in people_with_own_days:
        name = person["name"]
        if name_counts[name] > 1:
            name_indexes[name] = name_indexes.get(name, 0) + 1
            name = f"{name} ({name_indexes[name]})"
        own.append(
            f"{user_link(person.get('telegram_id'), name)} — "
            f"{WEEKDAYS_PLURAL[(6 + person['day_offset']) % 7]}"
        )
    title = title or READINESS_PHRASES["own_days"][0]
    return (f"{title} " + "; ".join(own)) if own else ""


def intro_text(service: dict, people: list[dict], year: int, month: int,
               deadline: datetime, tz, template: str | None = None,
               own_days_label: str | None = None,
               reverse_poll: bool = False, *,
               range_poll: bool = False) -> str:
    mentions = [
        user_link(person["telegram_id"], person["name"])
        if person["telegram_id"] else person["name"]
        for person in people if person["tasks"]
    ]
    default = (
        DEFAULT_READINESS_INTRO_REVERSE if reverse_poll
        else DEFAULT_READINESS_INTRO
    )
    selected_template = template
    if (
        range_poll and not reverse_poll
        and service.get("id") == "office_cleaning"
        and not template
    ):
        selected_template = DEFAULT_READINESS_RANGE_INTRO
    text = render_template(
        selected_template or default,
        clean_empty_people_line=not bool(template),
        service_name=service["name"],
        month=month_title(year, month),
        deadline=local_text(deadline, tz),
        people=", ".join(mentions),
    )
    # Свой шаблон содержит только выбранный администратором текст и поля.
    if template:
        return text
    note = own_days_note(people, own_days_label)
    if reverse_poll:
        # Пояснение режима относится только к встроенному вступлению.
        text += (
            "\n\n↔️ Режим «Наоборот»: отмечай только даты, когда НЕ сможешь "
            "служить. Остальные даты считаются доступными после твоего "
            "ответа."
        )
    return f"{text}\n\n{note}" if note else text


def question_text(service: dict, year: int, month: int,
                  template: str | None = None,
                  reverse_poll: bool = False, *,
                  range_poll: bool = False) -> str:
    """Вопрос Telegram-опроса над вариантами (не длиннее 300 символов —
    предел Telegram)."""
    values = dict(
        service_name=service["name"],
        month=month_title(year, month),
        month_in=MONTHS_IN[month - 1],
    )
    default = (
        DEFAULT_READINESS_QUESTION_REVERSE if reverse_poll
        else DEFAULT_READINESS_QUESTION
    )
    selected_template = template
    if (
        range_poll and not reverse_poll
        and service.get("id") == "office_cleaning"
        and not template
    ):
        selected_template = DEFAULT_READINESS_RANGE_QUESTION
    # Вопрос не содержит {people}; очистка строки упоминаний ему не нужна.
    text = (selected_template or default).format_map(_Values(values)).strip()
    if not text.strip():
        # Пустой вопрос Telegram не примет — опрос не запустился бы.
        text = render_template(default, **values)
    return text[:300]


def closed_text(service: dict, run: dict, template: str | None = None) -> str:
    year, month = month_of(run)
    return render_template(
        template or DEFAULT_READINESS_CLOSED,
        clean_empty_people_line=not bool(template),
        service_name=service["name"],
        month=month_title(year, month),
    )


def reminder_text(service: dict, run: dict, tz,
                  template: str | None = None, *, chat: bool = False) -> str:
    """Личное напоминание или (chat) общее — в чат служения, без имён."""
    year, month = month_of(run)
    return render_template(
        template or (
            DEFAULT_READINESS_CHAT_REMINDER if chat
            else DEFAULT_READINESS_REMINDER
        ),
        clean_empty_people_line=not bool(template),
        service_name=service["name"],
        month=month_title(year, month),
        deadline=local_text(run["deadline"], tz),
    )


async def launch_run(
    bot,
    registry,
    service: dict,
    year: int,
    month: int,
    deadline: datetime,
    tz,
    logger: logging.Logger,
    text_limit: int,
    *,
    actor_id: int | None = None,
) -> dict:
    """Опрос месяца в чате служения. ValueError — запуск невозможен."""
    chat_id = service.get("group_chat_id")
    if not chat_id:
        raise ValueError("Чат служения не привязан — опрос не запущен.")
    if not service.get("enabled", True):
        raise ValueError("Служение выключено — опрос не запущен.")
    key = month_key(year, month)
    if registry.get_readiness_run(service["id"], key) is not None:
        raise ValueError("Опрос на этот месяц уже есть.")
    if actor_id is not None:
        registry.require_active_service_editor(actor_id, service["id"])
    expected_plan = registry.schedule_plan_version(registry.get_schedule_plan(service["id"], key))
    dates = [day.isoformat() for day in month_sundays(year, month)]
    people = registry.readiness_people(service["id"])
    settings = registry.get_readiness_settings(service["id"])
    options = poll_options(
        registry, service["id"], year, month,
    )
    # Запись — до отправки: месяц занят (перезапуск, прерванный между
    # отправкой и записью, не вернёт старый опрос поверх нового).
    run = registry.create_readiness_run(
        service["id"], key,
        status="open",
        dates=dates,
        options=options,
        reverse_poll=settings["reverse_poll"],
        all_dates_option=True,
        deadline=deadline.astimezone(timezone.utc).isoformat(),
    )
    # Вступление может уйти несколькими сообщениями (длинный шаблон,
    # много упоминаний) — запоминаются все, чтобы убрать при сбое опроса.
    # Переход в общую тему (тема удалена или закрыта) — на каждую часть
    # отдельно, иначе отправленные части повторились бы.
    intro_ids: list[int] = []

    async def send_chunk(chat, text, **kwargs):
        message = await send_to_service_group(
            bot.send_message, chat, text, service,
            registry=registry, logger=logger, **kwargs,
        )
        intro_ids.append(message.message_id)
        return message

    poll_message = None
    sending_poll = False
    _LAUNCHING[0] += 1
    try:
        intro_body = intro_text(
            service, people, year, month, deadline, tz,
            settings.get("intro_template"), phrase(settings, "own_days"),
            settings["reverse_poll"],
            range_poll=any("window" in option for option in options),
        )
        note = grouped_options_note(options)
        if note and not settings.get("intro_template"):
            intro_body += "\n\n" + note
        intro = await send_telegram_screen(
            send_chunk, chat_id,
            intro_body,
            limit=text_limit,
        )
        sending_poll = True
        poll_message = await send_to_service_group(
            bot.send_poll, chat_id,
            question_text(
                service, year, month, settings.get("question_template"),
                settings["reverse_poll"],
                range_poll=any("window" in option for option in options),
            ),
            service, registry=registry, logger=logger,
            options=[
                *(option["label"] for option in options),
                AVAILABLE_ALL_LABEL,
                phrase(settings, "cant"),
            ],
            is_anonymous=False,
            allows_multiple_answers=True,
            # Вопрос — обычный текст: «&» или «<» из шаблона не должны
            # ломать отправку (у бота по умолчанию HTML).
            question_parse_mode=None,
        )
        attached = registry.attach_readiness_poll(
            run["id"],
            actor_id=actor_id, expected_plan=expected_plan,
            poll_id=poll_message.poll.id,
            chat_id=chat_id,
            message_id=poll_message.message_id,
            intro_message_id=intro_ids[0] if intro_ids else getattr(
                intro, "message_id", None
            ),
        )
    except BaseException as exc:
        # BaseException — и при отмене задачи запись не остаётся без опроса.
        if poll_message is not None:
            # Опрос в чате есть, но без записи его не подсчитать.
            logger.exception("Не удалось сохранить опрос готовности")
            await _abandon_poll(
                bot, registry, run, poll_message, chat_id, logger,
                actor_id=actor_id, archive_draft=isinstance(exc, StaleDraftRefresh),
            )
        elif sending_poll and isinstance(exc, (TelegramNetworkError,
                                               asyncio.TimeoutError)):
            # Ответ Telegram потерян: опрос мог появиться в чате. Месяц
            # остаётся занятым (без автоповтора), админ проверяет чат.
            registry.close_readiness_run(run["id"])
            registry.mark_readiness_run(
                run["id"], poll_stopped=True, result_sent=True,
                closed_announced=True,
            )
            raise ValueError(
                "Связь с Telegram прервалась при отправке опроса — проверьте "
                "чат служения: опрос мог появиться. Если он есть — "
                "остановите его вручную (голоса в нём не учитываются), "
                "затем «▶️ Запустить заново»."
            ) from exc
        else:
            # Без опроса вступление в чате лишнее: повторный запуск
            # прислал бы второе.
            for message_id in intro_ids:
                try:
                    await bot.delete_message(chat_id, message_id)
                except Exception:  # noqa: BLE001
                    logger.info("Вступление опроса не удалено", exc_info=True)
            registry.delete_readiness_run(run["id"])
        raise
    finally:
        _LAUNCHING[0] -= 1
    # Опрос записан — ранние голоса учитываются; сбой здесь опрос не отменяет.
    await replay_early_answers(registry, poll_message.poll.id, logger)
    # Утверждённый график и его публикации действуют до следующего утверждения.
    return attached


# Отправленные опросы, которые не удалось ни остановить, ни сохранить в
# базе: ежеминутная проверка пробует остановить их снова (до перезапуска).
_ORPHAN_POLLS: list[tuple[int, int]] = []
# Идёт отправка опроса — только тогда ответы на неизвестный опрос
# придерживаются (иначе чужие опросы заполняли бы буфер).
_LAUNCHING = [0]


async def stop_orphan_polls(bot, logger: logging.Logger) -> None:
    for chat_id, message_id in list(_ORPHAN_POLLS):
        if await stop_run_poll(
            bot, {"id": "orphan", "chat_id": chat_id, "message_id": message_id},
            logger,
        ):
            _ORPHAN_POLLS.remove((chat_id, message_id))


async def _abandon_poll(bot, registry, run: dict, poll_message, chat_id: int,
                        logger: logging.Logger, *, actor_id=None, archive_draft=False) -> None:
    """Опрос отправлен, но не привязан к записи. Остановлен — запись не
    нужна; не остановлен — запись остаётся закрытой с ID опроса, и
    ежеминутная проверка остановит его позже."""
    try:
        await bot.stop_poll(chat_id, poll_message.message_id)
    except Exception:  # noqa: BLE001
        logger.warning("Не удалось остановить опрос готовности", exc_info=True)
        try:
            # A closed replacement run hides a draft from the old run. When the
            # draft changed in flight, archive its latest version while attaching
            # the poll so the administrator can restore it under the new run.
            registry.attach_readiness_poll(
                run["id"], poll_id=poll_message.poll.id, chat_id=chat_id,
                message_id=poll_message.message_id, intro_message_id=None,
                actor_id=actor_id, archive_draft=archive_draft,
            )
            registry.close_readiness_run(run["id"])
            registry.mark_readiness_run(
                run["id"], result_sent=True, closed_announced=True,
            )
            return
        except Exception:  # noqa: BLE001
            logger.exception("Опрос готовности %s не сохранён", run["id"])
            _ORPHAN_POLLS.append((chat_id, poll_message.message_id))
    registry.delete_readiness_run(run["id"])


# Голоса, пришедшие между отправкой опроса и записью его ID (доли секунды):
# придерживаются и учитываются сразу после записи.
_EARLY_ANSWERS: dict[str, list[tuple[float, tuple]]] = {}
_EARLY_TTL = 120
_EARLY_LIMIT = 2000


def hold_early_answer(poll_id: str, *answer) -> bool:
    """False — не придержан: опрос сейчас не отправляется или буфер полон."""
    if not _LAUNCHING[0]:
        return False
    now = time_module.monotonic()
    for key in list(_EARLY_ANSWERS):
        _EARLY_ANSWERS[key] = [
            item for item in _EARLY_ANSWERS[key] if now - item[0] < _EARLY_TTL
        ]
        if not _EARLY_ANSWERS[key]:
            del _EARLY_ANSWERS[key]
    if sum(len(items) for items in _EARLY_ANSWERS.values()) >= _EARLY_LIMIT:
        # Переполнение (за доли секунды отправки — практически невозможно):
        # вытесняется самый старый ответ, а не новый, и это видно в логе.
        oldest = min(_EARLY_ANSWERS, key=lambda key: _EARLY_ANSWERS[key][0][0])
        _EARLY_ANSWERS[oldest].pop(0)
        if not _EARLY_ANSWERS[oldest]:
            del _EARLY_ANSWERS[oldest]
        logging.getLogger("reminder_bot.debug").warning(
            "Буфер ранних ответов опроса полон — вытеснен самый старый"
        )
    _EARLY_ANSWERS.setdefault(poll_id, []).append((now, answer))
    return True


async def replay_early_answers(registry, poll_id: str,
                               logger: logging.Logger) -> None:
    held = _EARLY_ANSWERS.pop(poll_id, [])
    if not held:
        return
    try:
        run = registry.get_readiness_run_by_poll(poll_id)
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось учесть ранние ответы в опросе")
        return
    if run is None:
        return
    for _, (telegram_id, username, full_name, option_ids) in held:
        try:
            registry.record_readiness_answer(
                poll_id, telegram_id, username, full_name,
                answer_dates(
                    option_ids, run.get("options") or run["dates"],
                    reverse_poll=run.get("reverse_poll", False),
                    all_dates_option=run.get("all_dates_option"),
                ),
            )
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось учесть ранний ответ в опросе")


_POLL_GONE = (
    "poll has already been closed",
    "message with poll to stop not found",
    "message to stop not found",
    "message not found",
    "message_id_invalid",
)


async def stop_run_poll(bot, run: dict, logger: logging.Logger) -> bool:
    """True — опрос остановлен (или уже закрыт / удалён в чате)."""
    if not run.get("message_id"):
        return True
    try:
        await bot.stop_poll(run["chat_id"], run["message_id"])
    except Exception as exc:  # noqa: BLE001
        if any(mark in str(exc).lower() for mark in _POLL_GONE):
            return True
        logger.info("Опрос готовности %s не остановлен", run["id"], exc_info=True)
        return False
    return True


def poll_link(run: dict) -> str | None:
    """Ссылка на опрос в супергруппе (t.me/c/…); для обычных групп — нет."""
    chat = str(run.get("chat_id") or "")
    if not chat.startswith("-100") or not run.get("message_id"):
        return None
    return f"https://t.me/c/{chat[4:]}/{run['message_id']}"


async def send_reminders(
    bot, registry, run: dict, service: dict, tz, logger: logging.Logger
) -> int:
    """Лично не ответившим из состава; кто не писал боту — пропускается."""
    summary = summarize(registry, run, with_plan=False)
    link = poll_link(run)
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📡 Открыть опрос", url=link)
    ]]) if link else None
    text = reminder_text(
        service, run, tz,
        registry.get_readiness_settings(service["id"]).get("reminder_template"),
    )
    sent = 0
    reminded = registry.reminded_readiness_ids(run["id"])
    withdrawal_cache = {}
    for person in summary.not_answered:
        telegram_id = person["telegram_id"]
        if not telegram_id or telegram_id in reminded:
            continue
        accounts = poll_reminder_recipient(registry, run, telegram_id, cache=withdrawal_cache)
        if not accounts or not reminded.isdisjoint(accounts):
            continue
        telegram_id = accounts[0]
        try:
            await bot.send_message(
                telegram_id, text, parse_mode=None, reply_markup=markup,
            )
            sent += 1
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            # Не писал боту, заблокировал или Telegram отклонил запрос —
            # повтор каждую минуту не поможет.
            logger.info(
                "Напоминание об опросе не доставлено %s: %s", telegram_id, exc
            )
        except Exception:  # noqa: BLE001
            # Временный сбой — следующая проверка повторит.
            logger.warning(
                "Напоминание об опросе не отправлено %s", telegram_id,
                exc_info=True,
            )
            continue
        registry.mark_readiness_reminded(run["id"], telegram_id)
        reminded.add(telegram_id)
    return sent


async def send_chat_reminder(
    bot, registry, run: dict, service: dict, tz, logger: logging.Logger
) -> None:
    """Общее напоминание в чат служения ответом на опрос — один раз;
    временный сбой — повтор следующей проверкой."""
    kind = f"chat-reminder-{run['id']}"
    if not run.get("chat_id") or registry.has_readiness_notice(
        service["id"], run["month"], kind
    ):
        # Уже отправлено (или некуда) — без подсчёта ответов каждую минуту.
        return
    if not any(
        person["telegram_id"]
        for person in summarize(registry, run, with_plan=False).not_answered
    ):
        # Ответили все, кто может голосовать, — напоминать некому.
        return
    if not run.get("chat_id") or not registry.claim_readiness_notice(
        service["id"], run["month"], kind
    ):
        return
    text = reminder_text(
        service, run, tz,
        registry.get_readiness_settings(service["id"]).get(
            "chat_reminder_template"
        ),
        chat=True,
    )
    try:
        await send_to_service_group(
            bot.send_message, run["chat_id"], text, service,
            registry=registry, logger=logger, parse_mode=None,
            reply_parameters=ReplyParameters(
                message_id=run["message_id"], allow_sending_without_reply=True,
            ) if run.get("message_id") else None,
        )
    except Exception as exc:  # noqa: BLE001
        if unreachable(exc):
            # Отметка остаётся (без повторов), но доставленным не считается.
            logger.info("Напоминание в чат служения не доставлено: %s", exc)
            return
        logger.warning("Напоминание в чат служения не отправлено", exc_info=True)
        registry.release_readiness_notice(service["id"], run["month"], kind)
        return
    registry.claim_readiness_notice(service["id"], run["month"], f"{kind}-sent")


# Решение 16: напоминание о незанятых днях — когда ответили ⅔ тех, кто
# может голосовать.
FREE_DAYS_SHARE = (2, 3)


def _choose_window_dates(slot_dates, slot_windows, availability, unavailable):
    """Use a remaining allowed day of a flexible period, never a fixed day."""
    dates = dict(slot_dates)
    available = dict(availability)
    for slot, (first, last) in slot_windows.items():
        _, task, person = slot
        original = dates[slot]
        blocked = unavailable.get(person, ())
        allowed = available.get(person)
        if original not in blocked and (original, task) not in blocked:
            continue
        if allowed is not None and original not in allowed and (original, task) not in allowed:
            continue
        for offset in range((last - first).days + 1):
            chosen = first + timedelta(days=offset)
            if chosen in blocked or (chosen, task) in blocked:
                continue
            dates[slot] = chosen
            if allowed is not None:
                available[person] = frozenset((*allowed, (chosen, task)))
            break
    return dates, available


def _skipped_slots(catalog):
    return frozenset((date.fromisoformat(d), t["name"]) for t in catalog for d in t.get("skip_dates", ()))


def free_days(registry, run: dict, summary: Summary) -> list[str]:
    """Даты недель, где ответившие не закрывают минимум задач."""
    from . import task_calendar
    catalog = task_calendar.apply(registry, run["service_id"], run.get("month"), registry.plan_tasks(run["service_id"]))
    settings = registry.get_readiness_settings(run["service_id"])
    people = {person["key"]: person for person in summary.people}
    weeks = tuple(date.fromisoformat(day) for day in run["dates"])
    options = run.get("options") or []
    option_week_map, date_week_map = option_weeks(options)
    range_windows = option_windows(options)
    free = {
        key: frozenset(
            week for day in days
            for week in (
                option_week_map.get(day)
                or date_week_map.get(option_parts(day)[0], ())
            )
        ) if options else frozenset(date.fromisoformat(day) for day in days)
        for key, days in summary.available.items()
    }
    slot_dates = {}
    slot_windows = {}
    for sunday in weeks:
        for task in catalog:
            for key, person in people.items():
                if task["name"] not in person["tasks"]:
                    continue
                window = range_windows.get(sunday.isoformat())
                if task["day"] is None and person["day_offset"] is None and window and window[0] != window[1]:
                    slot_windows[(sunday, task["name"], key)] = (
                        sunday + timedelta(days=window[0]), sunday + timedelta(days=window[1]),
                    )
                offset = task["day"]
                if offset is None:
                    offset = person["day_offset"]
                if offset is None:
                    offset = range_windows.get(
                        sunday.isoformat(), (settings["day_from"], settings["day_to"])
                    )[0]
                slot_dates[(sunday, task["name"], key)] = (
                    sunday + timedelta(days=offset)
                )
    availability = slot_availability(
        summary.available, people, weeks, slot_dates, options,
    ) if options else {}
    unavailable = _excluded_slot_availability(
        summary, people, weeks, slot_dates, options,
    )
    slot_dates, availability = _choose_window_dates(
        slot_dates, slot_windows, availability, unavailable,
    )
    plan = build_plan(PlanInput(
        dates=weeks, skipped=_skipped_slots(catalog),
        needed={task["name"]: task["needed"] for task in catalog},
        free=free,
        tasks={
            key: frozenset(person["tasks"])
            for key, person in people.items() if key in free
        },
        availability=availability,
        unavailable=unavailable,
        bundles=summary.bundles,
        slot_dates=slot_dates,
    ))
    open_slots = {(day, task) for day, task, _ in plan.gaps()}
    if not options:
        return [
            day for day in run["dates"]
            if any(
                event_day == date.fromisoformat(day)
                for event_day, _ in open_slots
            )
        ]
    result = []
    for option in options:
        if any(
            slot in open_slots for slot in option_slots(option)
        ):
            result.append(option_key(
                option["date"], option_task(option)
            ))
    return result


def free_days_text(run: dict, settings: dict, days: list[str],
                   ask_silent: bool) -> str:
    text = render_template(
        phrase(settings, "free_days"),
        days=", ".join(run_option_label(run, day) for day in days),
    )
    if ask_silent:
        text += " " + phrase(settings, "free_days_vote")
    return text


async def send_free_days_reminder(
    bot, registry, run: dict, service: dict, logger: logging.Logger
) -> None:
    """Решение 16: ответили ⅔ — один раз в чат служения ответом на опрос,
    какие дни никто не выбрал: пересмотреть выбор; не ответившим
    (если есть) — отметиться. Временный сбой — повтор следующей проверкой."""
    kind = f"free-days-{run['id']}"
    if not run.get("chat_id") or registry.has_readiness_notice(
        service["id"], run["month"], kind
    ):
        return
    summary = summarize(registry, run, with_plan=False)
    silent = [person for person in summary.not_answered if person["telegram_id"]]
    voters = len(summary.answered) + len(silent)
    share, of = FREE_DAYS_SHARE
    if not voters or len(summary.answered) * of < voters * share:
        return
    from . import task_calendar
    try:
        days = free_days(registry, run, summary)
    except task_calendar.CalendarError:
        # Keep the notice available until the administrator completes the calendar.
        return
    if not days or not registry.claim_readiness_notice(
        service["id"], run["month"], kind
    ):
        return
    text = free_days_text(
        run, registry.get_readiness_settings(service["id"]), days, bool(silent),
    )
    try:
        await send_to_service_group(
            bot.send_message, run["chat_id"], text, service,
            registry=registry, logger=logger, parse_mode=None,
            reply_parameters=ReplyParameters(
                message_id=run["message_id"], allow_sending_without_reply=True,
            ) if run.get("message_id") else None,
        )
    except Exception as exc:  # noqa: BLE001
        if unreachable(exc):
            logger.info("Напоминание о незанятых днях не доставлено: %s", exc)
            return
        logger.warning(
            "Напоминание о незанятых днях не отправлено", exc_info=True
        )
        registry.release_readiness_notice(service["id"], run["month"], kind)


def reminder_line(run: dict, settings: dict, now: datetime, tz,
                  sent: bool = True) -> str:
    """Когда напоминание (для «📊 Ход опроса»); sent — хоть одно
    напоминание (личное или в чат) доставлено."""
    days = settings["remind_days"]
    if days <= 0:
        return "🔔 Напоминание: выключено"
    remind_at = deadline_of(run) - timedelta(days=days)
    when = local_text(remind_at, tz)
    if datetime.fromisoformat(run["created_at"]) >= remind_at:
        return f"🔔 Напоминания не будет: опрос запущен позже {when}"
    if remind_at <= now:
        if not sent:
            return (
                f"🔔 Напоминание {when}: не отправлено — ответили все с "
                "Telegram или сбой доставки (бот повторит)"
            )
        return f"🔔 Напоминание отправлено {when}"
    return (
        f"🔔 Напоминание: {when} — лично не ответившим и общее в чат служения"
    )


def reminder_sent(registry, run: dict) -> bool:
    """Доставлено ли хоть одно напоминание опроса."""
    return bool(registry.reminded_readiness_ids(run["id"])) or (
        registry.has_readiness_notice(
            run["service_id"], run["month"], f"chat-reminder-{run['id']}-sent"
        )
    )


def deadline_of(run: dict) -> datetime:
    return datetime.fromisoformat(run["deadline"])


def reminder_due(run: dict, settings: dict, now: datetime) -> bool:
    """Пора напомнить; опросу, запущенному уже внутри окна напоминания
    (поздний или ручной запуск), напоминание не шлётся."""
    days = settings["remind_days"]
    if days <= 0:
        return False
    remind_at = deadline_of(run) - timedelta(days=days)
    return datetime.fromisoformat(run["created_at"]) < remind_at <= now


def month_of(run: dict) -> tuple[int, int]:
    # «YYYY-MM#id» — опрос, отложенный перезапуском.
    year, month = map(int, run["month"].split("#")[0].split("-"))
    return year, month


def latest_deadline_day(run: dict) -> date:
    """Последний день для срока: график нужен до начала месяца опроса."""
    return date(*month_of(run), 1) - timedelta(days=1)



# Запуск и закрытие одного служения — по очереди: ежеминутная проверка
# и кнопки админа не должны отправить два опроса или два итога.
_service_locks: dict[str, asyncio.Lock] = {}


def service_lock(service_id: str) -> asyncio.Lock:
    return _service_locks.setdefault(service_id, asyncio.Lock())


def admin_keyboard(service_id: str, *rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows,
        [InlineKeyboardButton(
            text="📅 График", callback_data=f"rdy:open:{service_id}"
        )],
    ])


_UNREACHABLE = ("chat not found", "user is deactivated", "bot was blocked")


def unreachable(exc: Exception) -> bool:
    """Получателю не доставить в принципе: повтор не поможет."""
    return isinstance(exc, TelegramForbiddenError) or (
        isinstance(exc, TelegramBadRequest)
        and any(mark in str(exc).lower() for mark in _UNREACHABLE)
    )


async def notify_admins(
    bot, registry, service_id: str, admin_id: int, text: str,
    logger: logging.Logger, text_limit: int, reply_markup=None,
    *, delivery_key: str | None = None, month: str | None = None,
) -> bool:
    """True — повторять не нужно: каждому админу уведомление доставлено или
    не может быть доставлено в принципе (не писал боту, заблокировал).
    False — был временный сбой, следующая проверка повторит."""
    from .admin_report import report_recipients

    done = True
    for recipient in report_recipients(registry, service_id, admin_id):
        # С delivery_key доставка отмечается на получателя: повтор идёт
        # только тем, у кого был временный сбой, без дублей остальным.
        kind = f"{delivery_key}:{recipient}" if delivery_key else None
        if kind and registry.has_readiness_notice(service_id, month, kind):
            continue
        try:
            await send_telegram_screen(
                bot.send_message, recipient, text, limit=text_limit,
                reply_markup=reply_markup,
            )
        except Exception as exc:  # noqa: BLE001
            if not unreachable(exc):
                done = False
                logger.warning(
                    "Уведомление об опросе готовности не отправлено %s",
                    recipient, exc_info=True,
                )
                continue
            # Не писал боту или заблокировал — без трассировки и повторов.
            logger.info(
                "Уведомление об опросе готовности не доставлено %s: %s",
                recipient, exc,
            )
        if kind:
            registry.claim_readiness_notice(service_id, month, kind)
    return done


async def close_run(
    bot, registry, run: dict, service: dict, tz, admin_id: int,
    logger: logging.Logger, text_limit: int, events_loader=None,
) -> bool:
    """Закрывает опрос и присылает админам итог. False — уже закрыт."""
    if not registry.close_readiness_run(run["id"]):
        return False
    await finish_run(
        bot, registry, registry.get_readiness_run_by_id(run["id"]), service,
        tz, admin_id, logger, text_limit, events_loader,
    )
    return True


async def announce_closed(
    bot, registry, run: dict, service: dict, logger: logging.Logger
) -> bool:
    """Сообщение в чат служения, что опрос завершён (ответом на опрос).
    True — отправлено или отправлять некуда; False — временный сбой."""
    if not run.get("chat_id") or not run.get("message_id"):
        return True
    try:
        await send_to_service_group(
            bot.send_message, run["chat_id"],
            closed_text(
                service, run,
                registry.get_readiness_settings(service["id"]).get(
                    "closed_template"
                ),
            ),
            service, registry=registry, logger=logger, parse_mode=None,
            reply_parameters=ReplyParameters(
                message_id=run["message_id"], allow_sending_without_reply=True,
            ),
        )
    except Exception as exc:  # noqa: BLE001
        if unreachable(exc):
            logger.info("Сообщение о завершении опроса не доставлено: %s", exc)
            return True
        logger.warning(
            "Сообщение о завершении опроса не отправлено", exc_info=True
        )
        return False
    return True


async def finish_run(
    bot, registry, run: dict, service: dict, tz, admin_id: int,
    logger: logging.Logger, text_limit: int, events_loader=None,
) -> None:
    """Шаги закрытия — остановка опроса в чате и итог админам; что не
    удалось, повторяет следующая проверка (без повтора удавшегося)."""
    if not run["poll_stopped"] and await stop_run_poll(bot, run, logger):
        registry.mark_readiness_run(run["id"], poll_stopped=True)
        run = {**run, "poll_stopped": 1}
    # Сообщение в чат — после остановки опроса; не дошло — повтор.
    if run["poll_stopped"] and not run.get("closed_announced") and (
        await announce_closed(bot, registry, run, service, logger)
    ):
        registry.mark_readiness_run(run["id"], closed_announced=True)
    if run["result_sent"]:
        return
    from .schedule_plan import ensure_plan, plan_summary, plan_text, visible_schedule

    try:
        # An administrator can approve a provisional schedule before the
        # deadline. Never propose it again or overwrite an Excel import.
        current = registry.get_schedule_plan(service["id"], run["month"])
        if current and current["approved"] is not None and (
            current.get("source") == "excel"
            or (current["run_id"] == run["id"] and not current["draft_changed"])
        ):
            summary = await asyncio.to_thread(summarize, registry, run, with_plan=False)
            text = progress_text(service["name"], run, summary, tz)
        else:
            # Итог — предложенный график (сохраняется в базе для правки).
            plan = await ensure_plan(registry, run, events_loader, logger)
            summary = await asyncio.to_thread(
                plan_summary, registry, plan, run
            )
            settings = registry.get_readiness_settings(service["id"])
            text = plan_text(
                service["name"], visible_schedule(registry, plan, working=True), summary, tz,
                (settings["day_from"], settings["day_to"]), empty=phrase(settings, "empty"),
            )
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось подвести итог опроса готовности")
        # Админам — один раз; итог не отмечается, следующая проверка
        # попробует составить график снова.
        await notify_admins(
            bot, registry, service["id"], admin_id,
            f"⚠️ {service['name']}: опрос завершён, но график составить пока "
            "не удалось — бот попробует снова, или откройте «📋 График».",
            logger, text_limit, reply_markup=admin_keyboard(service["id"]),
            delivery_key=f"resultfail-{run['id']}", month=run["month"],
        )
        return
    # Одно сообщение: доставка отмечается на получателя целиком (длинный
    # итог сокращается, полностью — «📋 График»).
    text = fit_one_screen("🗳 Опрос завершён\n\n" + text, text_limit)
    year, month = month_of(run)
    if await notify_admins(
        bot, registry, service["id"], admin_id, text, logger, text_limit,
        reply_markup=admin_keyboard(service["id"], [InlineKeyboardButton(
            text="📋 График: правка и утверждение",
            callback_data=f"rdy:plan:{service['id']}:{year:04d}{month:02d}",
        )]),
        delivery_key=f"result-{run['id']}", month=run["month"],
    ):
        registry.mark_readiness_run(run["id"], result_sent=True)


def preview_text(service: dict, people: list[dict], year: int, month: int,
                 start: datetime, tz,
                 window: tuple[int, int] = (0, 0)) -> str:
    polled = [person for person in people if person["tasks"]]
    without = [person["name"] for person in polled if not person["telegram_id"]]
    sundays = month_sundays(year, month)
    dates = (
        ", ".join(day.strftime("%d") for day in sundays) + f".{month:02d}"
        if window == (0, 0)
        else "; ".join(option_label(day.isoformat(), window) for day in sundays)
    )
    lines = [
        f"🗳 {local_text(start, tz)} — опрос готовности {service['name']} "
        f"на {month_title(year, month)}",
        f"Даты: {dates}",
        f"Опрашиваются {len(polled)} чел."
        + (f", без Telegram: {', '.join(without)} — соберите сами"
           if without else ""),
    ]
    if not service.get("group_chat_id"):
        lines.append("⚠️ Чат служения не привязан — опрос не запустится.")
    return "\n".join(lines)


def _missed(registry, service_id: str, key: str, settings: dict,
            start: datetime) -> bool:
    """Автозапуск должен был быть, но опроса нет и попытки не было:
    бот не работал всё окно. Включённый после времени запуска автозапуск
    — не пропуск."""
    enabled_at = settings.get("enabled_at")
    if (
        enabled_at is None
        or datetime.fromisoformat(enabled_at) > start
        or registry.has_readiness_notice(service_id, key, "launch")
    ):
        return False
    # Автозапуск пропускает утверждённый график без активного черновика.
    plan = registry.get_schedule_plan(service_id, key)
    return not (plan is not None and plan["run_id"] is None and not plan["draft_changed"])


async def _tick_service(
    bot, registry, service: dict, now: datetime, tz, admin_id: int,
    logger: logging.Logger, text_limit: int,
) -> None:
    settings = registry.get_readiness_settings(service["id"])
    if not settings["enabled"] or not service.get("enabled", True):
        return

    async def tell(text: str, kind: str | None = None,
                   key: str | None = None) -> bool:
        # С kind доставка отмечается на получателя: повтор — только тем,
        # кому не дошло.
        return await notify_admins(
            bot, registry, service["id"], admin_id, text, logger, text_limit,
            reply_markup=admin_keyboard(service["id"]),
            delivery_key=kind, month=key,
        )

    async def tell_missed(year: int, month: int, key: str) -> None:
        if registry.claim_readiness_notice(service["id"], key, "missed"):
            # Не дошло из-за временного сбоя — следующая проверка повторит.
            if not await tell(
                f"⚠️ Опрос готовности {service['name']} на "
                f"{month_title(year, month)} не был запущен вовремя — "
                "бот не работал. Запустите вручную или пропустите месяц.",
                "missed", key,
            ):
                registry.release_readiness_notice(service["id"], key, "missed")

    async with service_lock(service["id"]):
        # Опрос о текущем месяце: если бот пролежал до его начала, его
        # уже не запустить, но админы узнают об этом.
        current = month_key(now.year, now.month)
        start, _ = schedule(settings, now.year, now.month, tz)
        if registry.get_readiness_run(service["id"], current) is None and (
            _missed(registry, service["id"], current, settings, start)
        ):
            await tell_missed(now.year, now.month, current)

        year, month = target_month(now.date())
        key = month_key(year, month)
        start, deadline = schedule(settings, year, month, tz)
        if registry.get_readiness_run(service["id"], key) is not None:
            return
        free_plan = registry.get_schedule_plan(service["id"], key)
        if free_plan is not None and free_plan["run_id"] is None and not free_plan["draft_changed"]:
            return
        if start - timedelta(days=1) <= now < start:
            if registry.claim_readiness_notice(service["id"], key, "preview"):
                people = registry.readiness_people(service["id"])
                if not await tell(
                    preview_text(
                        service, people, year, month, start, tz,
                        (settings["day_from"], settings["day_to"]),
                    ),
                    "preview", key,
                ):
                    registry.release_readiness_notice(
                        service["id"], key, "preview"
                    )
        elif start <= now < deadline:
            from . import task_calendar
            # Автозапуск — одна попытка: после сбоя (нет прав на опрос,
            # чат недоступен) бот не повторяет вступление каждую минуту,
            # админ запускает вручную.
            if not registry.claim_readiness_notice(service["id"], key, "launch"):
                return
            try:
                await launch_run(
                    bot, registry, service, year, month, deadline, tz,
                    logger, text_limit,
                )
            except task_calendar.CalendarError as exc:
                registry.release_readiness_notice(service["id"], key, "launch")
                if registry.claim_readiness_notice(service["id"], key, "calendar"):
                    if not await tell(f"⚠️ {service['name']} · {month_title(year, month)}. {exc}", "calendar", key):
                        registry.release_readiness_notice(service["id"], key, "calendar")
            except ValueError as exc:
                await tell(
                    f"⚠️ Опрос готовности {service['name']} на "
                    f"{month_title(year, month)}: {exc}"
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "Не удалось запустить опрос готовности %s", service["id"]
                )
                await tell(
                    f"❌ Опрос готовности {service['name']} на "
                    f"{month_title(year, month)} отправить не удалось — "
                    "проверьте права бота в чате и запустите вручную."
                )
        elif deadline <= now and _missed(
            registry, service["id"], key, settings, start
        ):
            await tell_missed(year, month, key)


async def _tick_run(
    bot, registry, run: dict, now: datetime, tz, admin_id: int,
    logger: logging.Logger, text_limit: int, events_loader=None,
) -> None:
    service = registry.get_service(run["service_id"])
    if service is None:
        return
    settings = registry.get_readiness_settings(service["id"])
    async with service_lock(service["id"]):
        current = registry.get_readiness_run_by_id(run["id"])
        if current is None or current["status"] != "open":
            return
        if not current["poll_id"]:
            # Запись без опроса в чате: запуск прервался между записью и
            # отправкой. Через 5 минут — убрать, месяц снова свободен.
            created = datetime.fromisoformat(current["created_at"])
            if now - created > timedelta(minutes=5):
                registry.delete_readiness_run(current["id"])
                logger.warning(
                    "Удалена запись опроса %s без опроса в чате", current["id"]
                )
            return
        if now >= deadline_of(current):
            await close_run(
                bot, registry, current, service, tz, admin_id, logger,
                text_limit, events_loader,
            )
        else:
            if reminder_due(current, settings, now):
                # Отметка — на человека после доставки: идемпотентно.
                await send_reminders(bot, registry, current, service, tz, logger)
                await send_chat_reminder(
                    bot, registry, current, service, tz, logger
                )
            await send_free_days_reminder(
                bot, registry, current, service, logger
            )


def settle_parked_run(registry, parked: dict, logger: logging.Logger) -> None:
    """Перезапуск прервался. Вызывать под service_lock: снимок отложенного
    опроса перечитывается — перезапуск мог уже вернуть его на место."""
    parked = registry.get_readiness_run_by_id(parked["id"])
    if parked is None or "#" not in parked["month"]:
        return
    key = parked["month"].split("#")[0]
    current = registry.get_readiness_run(parked["service_id"], key)
    if current is not None and current["status"] == "open" and not (
        current["poll_id"]
    ):
        # Запись нового опроса без опроса в чате (бот упал до отправки) —
        # нового опроса нет.
        registry.delete_readiness_run(current["id"])
        current = None
    if current is not None and current["id"] != parked["id"] and (
        current["status"] != "skipped"
    ):
        # Новый опрос есть — старый с ответами больше не нужен.
        registry.delete_readiness_run(parked["id"])
        logger.info("Удалён опрос %s, отложенный перезапуском", parked["id"])
        return
    if current is not None and current["status"] == "skipped":
        # Пропуск месяца не должен стереть ответы отложенного опроса.
        registry.delete_readiness_run(current["id"])
    registry.move_readiness_run(parked["id"], key)
    registry.close_readiness_run(parked["id"])
    # Опрос в чате уже остановлен; итог и сообщение о завершении — обычным
    # порядком (если ещё не были).
    registry.mark_readiness_run(parked["id"], poll_stopped=True)
    logger.info("Возвращён опрос %s после прерванного перезапуска", parked["id"])


async def run_readiness_tick(
    bot, registry, now: datetime, tz, admin_id: int,
    logger: logging.Logger, text_limit: int, events_loader=None,
) -> None:
    """Раз в минуту: превью накануне, автозапуск, напоминание, срок.
    Сбой одного служения не мешает остальным."""
    if _ORPHAN_POLLS:
        await stop_orphan_polls(bot, logger)
    for parked in registry.list_parked_readiness_runs():
        try:
            async with service_lock(parked["service_id"]):
                settle_parked_run(registry, parked, logger)
        except Exception:  # noqa: BLE001
            logger.exception("Сбой разбора отложенного опроса %s", parked["id"])
    for service in registry.list_services():
        try:
            await _tick_service(
                bot, registry, service, now, tz, admin_id, logger, text_limit
            )
        except Exception:  # noqa: BLE001
            logger.exception("Сбой опроса готовности %s", service["id"])
    for run in registry.list_open_readiness_runs():
        try:
            await _tick_run(
                bot, registry, run, now, tz, admin_id, logger, text_limit,
                events_loader,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Сбой опроса готовности %s", run["id"])
    for run in registry.list_unfinished_readiness_runs():
        service = registry.get_service(run["service_id"])
        closed_at = datetime.fromisoformat(run["closed_at"] or run["created_at"])
        if service is None or now - closed_at > timedelta(days=1):
            # Сутки без успеха (админы недоступны, опрос не остановить) —
            # больше не пытаться каждую минуту; итог есть в «📊 Итог опроса».
            registry.mark_readiness_run(
                run["id"], poll_stopped=True, result_sent=True,
                closed_announced=True,
            )
            continue
        try:
            async with service_lock(service["id"]):
                # Перечитать под блокировкой: «⏹ Завершить» могло только что
                # закрыть опрос и отправить итог — без повтора.
                current = registry.get_readiness_run_by_id(run["id"])
                if current is None or (
                    current["poll_stopped"] and current["result_sent"]
                    and current["closed_announced"]
                ):
                    continue
                await finish_run(
                    bot, registry, current, service, tz, admin_id, logger,
                    text_limit, events_loader,
                )
        except Exception:  # noqa: BLE001
            logger.exception("Сбой закрытия опроса готовности %s", run["id"])

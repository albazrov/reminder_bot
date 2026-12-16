"""Approved weekly assignments used by group reminder template fields."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from string import Formatter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .service_registry import ServiceRegistry


_REFERENCE = re.compile(
    r"service_assignments\[([a-z][a-z0-9_-]*)(?::([a-f0-9]{10}))?\]"
)


class AssignmentFieldResolutionError(ValueError):
    """A stored assignment reference cannot be resolved unambiguously."""


def assignment_reference(value: str) -> tuple[str, str | None] | None:
    match = _REFERENCE.fullmatch(value)
    return (match[1], match[2]) if match else None


def assignment_field(service_id: str, task: str | None = None) -> str:
    from .service_registry import task_token

    reference = service_id + (f":{task_token(task)}" if task else "")
    value = f"service_assignments[{reference}]"
    if assignment_reference(value) is None:
        raise ValueError("Не удалось создать поле для этого служения.")
    return "{" + value + "}"


@dataclass
class AssignmentFields:
    week: str = ""
    services: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    state: tuple = ()
    dated_week: str = ""
    dated_services: dict[str, str] = field(default_factory=dict)
    # Service, task, full name and effective date interval rendered by dated fields.
    coverage: set[tuple[str, str, str, date, date]] = field(default_factory=set)


def resolve_assignment_fields(
    registry: ServiceRegistry, service_id: str, event_day: date, template: str, cutoff: date,
    task: str | None = None,
    *, source_sunday: str | None = None, legacy_layout: bool = False,
) -> AssignmentFields:
    from .event_notes import source_sunday_for_event, validate_event_sunday
    from .presentation import display_name, person_label, group_task_labels, format_assignment_group, task_emoji
    from .schedule_plan import WEEKDAYS, _effective_plan_assignments
    from .excel_parser import is_informational_name
    from .service_registry import task_token
    from .services import normalized_name, sort_tasks_for_display

    fields = [name for _, name, _, _ in Formatter().parse(template) if name]
    references = {
        name: reference for name in fields
        if (reference := assignment_reference(name)) is not None
    }
    result = AssignmentFields()
    if "week_task_assignments" not in fields and not references:
        return result
    sunday = (
        validate_event_sunday(source_sunday).isoformat()
        if source_sunday is not None
        else source_sunday_for_event(registry, service_id, event_day, task)
    )
    if sunday is None:
        raise AssignmentFieldResolutionError(
            "Не найдено воскресное событие утверждённого графика."
        )
    states = []
    cache: dict[tuple[str, str | None, bool], tuple[str, str]] = {}

    def render(source_id: str, token: str | None, *, own: bool) -> tuple[str, str]:
        cache_key = source_id, token, own
        if cache_key in cache:
            return cache[cache_key]
        service = registry.get_service(source_id)
        if service is None:
            raise AssignmentFieldResolutionError(
                "Служение в поле назначений больше не существует."
            )
        plan = registry.get_schedule_plan(source_id, sunday[:7])
        if plan is None or plan.get("approved") is None:
            result.warnings.append(
                f"«{service['name']}»: нет утверждённого графика; поле пустое."
            )
            states.append((cache_key, "unapproved"))
            cache[cache_key] = ("", "")
            return cache[cache_key]
        names = {
            entry["name"] for entry in plan.get("approved_tasks") or []
        } | {
            name for slots in plan["approved"].values() for name in slots
        }
        selected = None
        if token:
            matches = [name for name in names if task_token(name) == token]
            if len(matches) != 1:
                raise AssignmentFieldResolutionError(
                    f"«{service['name']}»: задача поля удалена, переименована "
                    "или неоднозначна. Выберите поле заново."
                )
            selected = matches[0]
        people = registry.readiness_people(source_id)
        by_key = {person["key"]: person for person in people}
        replacement_people: dict[str, dict] = {}
        assignments = _effective_plan_assignments(
            registry, plan, people, keyed=True, source_sunday=sunday,
            replacement_people=replacement_people,
        )
        by_key.update(replacement_people)
        source_day = date.fromisoformat(sunday)
        windows = {
            item["name"]: tuple(item["window"])
            for item in plan.get("approved_tasks") or plan.get("tasks") or []
            if "window" in item
        }
        fixed_assignments = {}
        flexible_assignments = {}
        if windows:
            fixed_slots = {
                task_name: list(keys)
                for task_name, keys in (
                    (plan.get("approved_fixed_days") or {})
                    .get(sunday, {})
                ).items()
                if keys
            }
            if fixed_slots:
                fixed_sources = {
                    task_name: [
                        by_key.get(key, {}).get("name", key)
                        for key in keys
                    ]
                    for task_name, keys in fixed_slots.items()
                }
                fixed_plan = {
                    **plan,
                    "approved": {sunday: fixed_slots},
                }
                fixed_assignments = _effective_plan_assignments(
                    registry, fixed_plan, people, keyed=True,
                    source_sunday=sunday,
                    replacement_people=replacement_people,
                    replacement_sources=fixed_sources,
                )
                flexible_slots = {
                    task_name: [
                        key for key in keys
                        if key not in fixed_slots.get(task_name, ())
                    ]
                    for task_name, keys in plan["approved"].get(sunday, {}).items()
                    if task_name in windows
                }
                flexible_sources = {
                    task_name: [by_key.get(key, {}).get("name", key) for key in keys]
                    for task_name, keys in flexible_slots.items()
                }
                flexible_assignments = _effective_plan_assignments(
                    registry, {**plan, "approved": {sunday: flexible_slots}},
                    people, keyed=True, source_sunday=sunday,
                    replacement_people=replacement_people,
                    replacement_sources=flexible_sources,
                )
                by_key.update(replacement_people)
        fixed_records = {
            (day.isoformat(), task_name, key)
            for day, tasks in fixed_assignments.items()
            for task_name, keys in tasks.items()
            for key in keys
        }
        flexible_records = {
            (day.isoformat(), task_name, key)
            for day, tasks in flexible_assignments.items()
            for task_name, keys in tasks.items()
            for key in keys
        }
        visible_labels = group_task_labels(registry, source_id)
        groups = {}
        dated_groups = {}
        legacy_lines = []
        legacy_dated_lines = []
        rows = []
        for day, tasks in sorted(assignments.items()):
            for name, keys in sort_tasks_for_display(
                tasks.items(), source_id, name=lambda item: item[0],
            ):
                if (selected and name != selected) or is_informational_name(name)[0]:
                    continue
                for key in dict.fromkeys(keys):
                    if not key:
                        continue
                    record = (day.isoformat(), name, key)
                    kinds = [record in fixed_records]
                    undated_added = False
                    if kinds[0] and record in flexible_records:
                        kinds.append(False)
                    for is_fixed in kinds:
                        window = windows.get(name)
                        if day < cutoff and not (
                            window and not is_fixed
                            and source_day + timedelta(days=window[1]) >= cutoff
                        ):
                            continue
                        person = by_key.get(key)
                        label = (
                            person_label(name, key, {(name, key): person})
                            if own and person else display_name(person, key)
                        )
                        if window and not is_fixed:
                            start = source_day + timedelta(days=window[0])
                            end = source_day + timedelta(days=window[1])
                            dated_label = (
                                f" — {start:%d.%m} ({WEEKDAYS[start.weekday()]}) – "
                                f"{end:%d.%m} ({WEEKDAYS[end.weekday()]})"
                            )
                            day_label = dated_label
                        else:
                            dated_label = f" — {day:%d.%m.%Y}"
                            day_label = (
                                f" — {day:%d.%m}"
                                if day != event_day else ""
                            )
                        groups.setdefault((name, day_label), []).append(label)
                        if legacy_layout:
                            legacy_day = (
                                dated_label if window and not is_fixed else
                                (f" — {day:%d.%m}" if day.isoformat() != sunday else "")
                            ) if own else ""
                            heading = f"{task_emoji(name)} {name}" if normalized_name(name) in visible_labels else ""
                            if own or (day >= cutoff and not undated_added):
                                legacy_lines.append(
                                    f"{heading}{legacy_day} — {label}".removeprefix(" — ")
                                )
                                undated_added = True
                            legacy_dated_lines.append(
                                f"{heading}{dated_label} — {label}".removeprefix(" — ")
                            )
                        first, last = (start, end) if window and not is_fixed else (day, day)
                        result.coverage.add((source_id, name, (person or {}).get("name") or key, first, last))
                        dated_groups.setdefault((name, dated_label), []).append(label)
                        rows.append((day.isoformat(), name, key, label, day_label, dated_label))
        def render_groups(values):
            return "\n\n".join(
                format_assignment_group(name, labels,
                                        show_label=normalized_name(name) in visible_labels,
                                        date_label=day_label, compact=True)
                for (name, day_label), labels in values.items()
            )
        value = (
            ("\n".join(legacy_lines), "\n".join(legacy_dated_lines))
            if legacy_layout else (render_groups(groups), render_groups(dated_groups))
        )
        states.append((cache_key, "approved", tuple(rows), tuple(sorted(visible_labels))))
        cache[cache_key] = value
        return value

    if "week_task_assignments" in fields:
        result.week, result.dated_week = render(service_id, None, own=True)
    for reference, (source_id, token) in references.items():
        key = reference[len("service_assignments["):-1]
        result.services[key], result.dated_services[key] = render(source_id, token, own=False)
    result.state = (sunday, cutoff.isoformat(), tuple(states))
    return result

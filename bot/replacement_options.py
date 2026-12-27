"""Read-only previews of a replacement and optional exchanges of assignments."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .personal_delivery import current_roster_account
from .task_rules import dependent_tasks


def _contact(person):
    return {"name": person["name"], "telegram_id": person.get("telegram_id"),
            "username": person.get("username") or ""}


@dataclass
class _Day:
    day: date
    tasks: list[dict]
    assigned: dict[str, list[str]]
    names: dict[tuple[str, str], str]
    saved_ids: dict[tuple[str, str], int | None]

    def change(self, task, old_key, substitute):
        return {
            "event_date": self.day, "task": task, "old_key": old_key,
            "old_name": self.names[task, old_key], "substitute": _contact(substitute),
            "old_telegram_id": self.saved_ids.get((task, self.names[task, old_key])),
            "expected_assignments": self.assigned, "expected_tasks": self.tasks,
        }

    def duty(self, task):
        return next((duty for duty, anchors in dependent_tasks(self.tasks).items()
                     if task in anchors), None)


def _warnings(days, task, changes, key_for):
    warnings = []
    mismatches = 0
    for day in days:
        assignments = day.assigned.copy()
        for change in changes:
            if change["event_date"] != day.day:
                continue
            person = change["substitute"]
            role = change["task"]
            key = key_for(person["name"], role, person["telegram_id"])
            assignments[role] = [key if value == change["old_key"] else value
                                 for value in assignments.get(role, [])]
        for linked, anchors in dependent_tasks(day.tasks).items():
            if task != linked and task not in anchors:
                continue
            current = assignments.get(linked, [])
            team = {key for anchor in anchors for key in assignments.get(anchor, [])}
            if not current:
                warnings.append(f"⚠️ {day.day:%d.%m} · {linked}: ответственный не назначен.")
            elif not team.intersection(current):
                mismatches += 1
                if len(anchors) == 1:
                    warnings.append(
                        f"⚠️ {day.day:%d.%m} «{anchors[0]}» и «{linked}» выполнят разные люди."
                    )
                else:
                    warnings.append(f"⚠️ {day.day:%d.%m} · {linked}: ответственный вне смены.")
    return warnings, mismatches


def build_options(registry, service_id, event_date, task, old_name, substitute, events):
    """Return one group per date choice, with the unchanged duty first in each."""
    from .schedule_plan import assignment_name

    people = registry.readiness_people(service_id)
    by_key = {person["key"]: person for person in people}
    by_id = {person["telegram_id"]: person["key"] for person in people if person["telegram_id"]}
    aliases = registry.replacement_aliases(service_id, people)

    def key_for(name, role, telegram_id=None):
        if telegram_id:
            return by_id.get(telegram_id, name)
        matches = [p["key"] for p in people if p["name"] == name and role in p["tasks"]]
        return matches[0] if len(matches) == 1 else aliases.get(name, name)

    def contact(key, name):
        return by_key.get(key, {"name": name})

    # Keep the effective spelling for the next link in an existing replacement
    # chain, even if the participant has another name in the roster.
    rows = {}
    for event in events:
        if event.service_id == service_id:
            for item in event.assignments:
                if item.name and not item.is_informational:
                    rows.setdefault(event.event_date, []).append((item.task, item.name))

    def snapshot(day):
        iso = day.isoformat()
        tasks = registry.manual_replacement_tasks(service_id, iso)
        assigned = registry.effective_assignments(service_id, iso, keyed=True)
        replacements = {(row["task"], row["new_name"]): current_roster_account(people, row.get("telegram_id"))
                        for row in registry.list_replacements(service_id, iso)}
        names = {(role, key_for(name, role, replacements.get((role, name)))): name
                 for role, name in rows.get(day, ())}
        return _Day(day, tasks, assigned, names, replacements)

    first = snapshot(event_date)
    old_key = next((key for (role, key), name in first.names.items()
                    if role == task and name == old_name), key_for(old_name, task))
    missing = first.names.get((task, old_key)) != old_name or (
        bool(first.assigned) and old_key not in first.assigned.get(task, [])
    )
    first.names[task, old_key] = old_name
    new_key = key_for(substitute["name"], task, substitute.get("telegram_id"))
    initial = first.change(task, old_key, substitute)
    options = []

    def add_group(days, primary):
        duty = first.duty(task)
        if any(day.duty(task) != duty for day in days):
            duty = None
        holders = {}
        if duty:
            for day in days:
                keys = day.assigned.get(duty, [])
                if len(keys) == 1:
                    holders[day.day] = keys[0]
                    day.names.setdefault((duty, keys[0]), contact(keys[0], assignment_name(keys[0]))["name"])
        before = {day.day: day.names[duty, holders[day.day]] if day.day in holders else ""
                  for day in days if duty}

        def option(extra):
            changes = primary + extra
            for change in changes:
                if change["old_telegram_id"] is None:
                    change["old_telegram_id"] = by_key.get(change["old_key"], {}).get("telegram_id")
            warnings, mismatches = _warnings(days, task, changes, key_for)
            outside_team = len(changes) == 1 and mismatches > 0 and any(
                item["name"] == task and item.get("dependency_mode") == "preferred"
                and item.get("requires_any") for item in first.tasks
            )
            if outside_team:
                warnings = [
                    f"⚠️ {substitute['name']} не входит в смену {first.day:%d.%m}. "
                    "Связь желательная.\nВсё равно назначить?"
                ]
            error = None
            linked = any(task == name or task in anchors
                         for name, anchors in dependent_tasks(first.tasks).items())
            if missing:
                error = "Назначение изменилось. Откройте график заново."
            elif linked or len(changes) > 1:
                try:
                    registry.validate_replacement_batch(service_id, changes)
                except ValueError as exc:
                    error = str(exc)
            elif old_key == new_key or new_key in first.assigned.get(task, ()):
                error = "Проверьте назначение и выберите другого участника."
            return {
                "changes": changes, "swap_date": days[1].day if len(days) == 2 else None,
                "duty": duty, "duty_changed": bool(extra), "duty_before": before,
                "warnings": warnings, "error": error, "outside_team": outside_team,
            }, mismatches

        base, mismatches = option([])
        options.append(base)
        if missing or not mismatches or len(holders) != len(days):
            return
        if len(days) == 1:
            if holders[event_date] != old_key:
                return
            extra = [first.change(duty, old_key, substitute)]
        else:
            second = days[1]
            left, right = holders[event_date], holders[second.day]
            if left == right:
                return
            extra = [
                first.change(duty, left, contact(right, before[second.day])),
                second.change(duty, right, contact(left, before[event_date])),
            ]
        alternate, remaining = option(extra)
        if remaining < mismatches:
            options.append(alternate)

    add_group([first], [initial])
    if missing:
        return options
    for day in sorted(rows):
        if day == event_date or not any(role == task for role, _ in rows[day]):
            continue
        second = snapshot(day)
        if (task, new_key) not in second.names or new_key not in second.assigned.get(task, []):
            continue
        add_group([first, second], [
            initial, second.change(task, new_key, contact(old_key, old_name)),
        ])
    return options

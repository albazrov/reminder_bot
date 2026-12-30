"""Rules for an additional duty performed by a member of the day's team."""
from __future__ import annotations

from collections.abc import Callable, Mapping


def dependency_fields(task: dict) -> dict:
    """Keep legacy snapshots without a mode distinct from both explicit modes."""
    if not task.get("requires_any"):
        return {}
    fields = {"requires_any": list(task["requires_any"])}
    if task.get("dependency_mode") is not None:
        fields["dependency_mode"] = task["dependency_mode"]
    return fields


def dependency_modes(tasks: list[dict]) -> dict[str, str]:
    return {
        task["name"]: task["dependency_mode"]
        for task in tasks if task.get("requires_any") and task.get("dependency_mode")
    }


def dependent_tasks(tasks: list[dict]) -> dict[str, tuple[str, ...]]:
    return {
        task["name"]: tuple(task["requires_any"])
        for task in tasks if task.get("requires_any")
    }


def dependency_rules(tasks: list[dict]) -> dict[str, tuple[str | None, frozenset[str]]]:
    """Alternative tasks can be displayed in any order without changing the rule."""
    return {
        task["name"]: (task.get("dependency_mode"), frozenset(task["requires_any"]))
        for task in tasks if task.get("requires_any")
    }


class AssignmentWarnings(ValueError):
    def __init__(self, warnings: list[str]):
        self.warnings = warnings
        super().__init__("\n".join(warnings))


class EditorAssignmentWarning(str):
    """A manual exception for the administrator, never a public schedule note."""


class EditorQualificationWarning(EditorAssignmentWarning):
    """The editor displays this alongside its other per-assignee skill checks."""


def assignment_issues(
    tasks: list[dict], slots: Mapping[str, Mapping[str, list[str]]],
    skills: Mapping[str, set[str]], *, complete: bool, editor_override: bool = False,
    accept_exception: Callable[[dict], bool] | None = None,
) -> tuple[list[str], list[str]]:
    rules = dependent_tasks(tasks)
    modes = dependency_modes(tasks)
    errors = []
    warnings = []

    def report_exception(message: str, kind: str, person: str, roles=()) -> None:
        accepted = accept_exception and accept_exception({
            "day": day, "task": task, "kind": kind, "person": person, "roles": sorted(roles),
        })
        if editor_override:
            warning = EditorQualificationWarning if kind == "qualification" else EditorAssignmentWarning
            warnings.append(warning(message))
        elif not accepted:
            errors.append(message)

    known = {task["name"] for task in tasks}
    if any(not set(anchors) <= known for anchors in rules.values()):
        return ["В графике отсутствует основная задача дополнительной обязанности."], []
    for day, assigned in sorted(slots.items()):
        omitted = {t["name"] for t in tasks if day in t.get("skip_dates", ())}
        for name in sorted(omitted):
            if assigned.get(name):
                errors.append(f"{day} · {name}: задача не нужна.")
        for task, anchors in rules.items():
            # Even without the duty, active anchors must stay distinct.
            people = [] if task in omitted else assigned.get(task, [])
            if len(people) > 1 or len(people) != len(set(people)):
                errors.append(f"{day} · {task}: нужен ровно один ответственный.")
            if complete and task not in omitted and not people:
                warnings.append(f"{day} · {task}: ответственный не назначен.")
            team = {
                person for anchor in anchors for person in assigned.get(anchor, [])
            }
            if complete:
                for anchor in anchors:
                    if anchor in omitted:
                        continue
                    minimum = next(
                        item.get("needed", 1) for item in tasks
                        if item["name"] == anchor
                    )
                    if len(assigned.get(anchor, [])) < minimum:
                        warnings.append(
                            f"{day} · {anchor}: не хватает ответственных "
                            f"({len(assigned.get(anchor, []))} из {minimum})."
                        )
            for name in (task, *anchors):
                values = assigned.get(name, [])
                if len(values) != len(set(values)):
                    errors.append(f"{day} · {name}: человек назначен дважды.")
            for person in people:
                if person not in team and modes.get(task) != "preferred":
                    message = f"{day} · {task}: ответственный не входит в смену."
                    if modes.get(task) == "required":
                        report_exception(message, "required", person, anchors)
                    else:
                        warnings.append(message)
                if task not in skills.get(person, set()):
                    who = f"«{person}»" if editor_override else "человека"
                    report_exception(f"{day} · {task}: у {who} нет допуска к задаче.", "qualification", person)
            for person in sorted(team):
                overlap = [anchor for anchor in anchors if person in assigned.get(anchor, [])]
                if len(overlap) > 1:
                    report_exception(
                        f"{day}: старший и участник смены должны быть разными людьми.",
                        "overlap", person, overlap,
                    )
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings))


def assignment_errors(
    tasks: list[dict], slots: Mapping[str, Mapping[str, list[str]]],
    skills: Mapping[str, set[str]], *, complete: bool,
) -> list[str]:
    errors, warnings = assignment_issues(tasks, slots, skills, complete=complete)
    return errors + warnings


def compatible(tasks: list[dict], first: str, second: str) -> bool:
    rules = dependent_tasks(tasks)
    return second in rules.get(first, ()) or first in rules.get(second, ())

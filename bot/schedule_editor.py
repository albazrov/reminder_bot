"""Monthly schedule editor. Clients send operations, never complete trusted snapshots."""
from __future__ import annotations

import base64
import json
from copy import deepcopy
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from . import assembly, editor_settings, readiness, schedule_plan, together_approval, task_calendar
from .assignment_fields import AssignmentFieldResolutionError
from .services import normalized_name, split_day_key, task_day_key
from .task_rules import EditorQualificationWarning


class EditorConflict(ValueError):
    """The displayed snapshot is no longer current."""


def plan_current(run: dict | None, plan: dict | None) -> bool:
    """Excel survives unrelated polls. Generated drafts belong to one specific poll or no poll."""
    if plan is None:
        return False
    if plan.get("source") == "excel":
        return True
    if plan["run_id"] is None:
        return run is None or run["status"] == "skipped"
    return run is not None and run["status"] in ("open", "closed") and plan["run_id"] == run["id"]


def _changes(before, after, before_days=None, after_days=None):
    changes = []
    for day in sorted(before.keys() | after.keys()):
        old, new = before.get(day, {}), after.get(day, {})
        for task in dict.fromkeys([*old, *new]):
            previous = (before_days or {}).get(day, {}).get(task, "")
            current = (after_days or {}).get(day, {}).get(task, "")
            if old.get(task, []) != new.get(task, []) or (old.get(task) and previous != current):
                item = {"day": day, "task": task, "before": old.get(task, []), "after": new.get(task, [])}
                if before_days is not None:
                    item.update(before_period=previous, after_period=current)
                changes.append(item)
    return changes


def _set_slots(plan, day, changes):
    """Apply all duties for the day before pruning vacated one-off dates."""
    slots = plan["slots"].setdefault(day, {})
    slots.update(changes)
    days = plan["days"].get(day, {})
    for saved in list(days):
        key, role = split_day_key(saved)
        if role is None:
            stays = any(key in assigned for assigned in slots.values())
        else:
            stays = key in slots.get(role, [])
        if not stays:
            del days[saved]
    if not days:
        plan["days"].pop(day, None)


def _assign(plan, day, task, keys, offsets=None):
    _set_slots(plan, day, {task: keys})
    if offsets:
        days = plan["days"].setdefault(day, {})
        for key, offset in offsets.items():
            days[task_day_key(key, task)] = offset


def _maximum(task):
    return 1 if task.get("requires_any") else task.get("max") or task.get("needed", 1)


def _active_tasks(plan, catalog, service):
    """Map the draft's spelling to the current catalog name used by the roster."""
    if not catalog and schedule_plan.implicit_plan(plan):
        return {plan["tasks"][0]["name"]: service["name"]}
    enabled = {
        normalized_name(name): item["name"] for item in catalog if item["enabled"]
        for name in (item["name"], *item["aliases"])
    } if catalog else {normalized_name(service["name"]): service["name"]}
    hidden = schedule_plan.disabled_schedule_tasks(catalog)
    result = {}
    for role in plan["tasks"]:
        name = normalized_name(role["name"])
        if name in enabled and name not in hidden:
            result[role["name"]] = enabled[name]
    return result


def _editor_people(people, active_tasks):
    """Expose the same qualifications to the picker and validation without changing the roster."""
    aliases = [(saved, current) for saved, current in active_tasks.items() if saved != current]
    if not aliases:
        return people
    result = []
    for person in people:
        tasks = list(person["tasks"])
        tasks.extend(saved for saved, current in aliases if current in person["tasks"])
        result.append({**person, "tasks": tasks})
    return result


def _edit(plan, operation, by_key, active_tasks):
    kind = operation.get("op")
    swap = kind in ("swap", "swap_tasks")
    day, task = operation.get("day"), operation.get("task")
    role = next((item for item in plan["tasks"] if item["name"] == task), None)
    if day not in plan["dates"] or not role or (not swap and kind not in ("replace", "remove", "add")):
        raise ValueError("Проверьте выбранное действие, дату и задачу.")
    if day in role.get("skip_dates", ()):
        raise ValueError("На эту дату задача не нужна.")
    if not swap and task not in active_tasks:
        raise ValueError("Задача выключена или удалена. Откройте редактирование графика заново.")
    current = list(plan["slots"].get(day, {}).get(task, []))
    changes = {task: current}
    old = operation.get("person")
    if kind != "add" and old not in current:
        raise ValueError("В выбранной задаче нет такого назначения.")
    if kind == "remove":
        current.remove(old)
    else:
        new = operation.get("other_person" if swap else "new_person")

        def check(person, target, target_task):
            if not isinstance(person, str) or not by_key.get(person, {}).get("in_roster"):
                raise ValueError(f"{target} · {target_task}: участника нет в составе служения.")
            if person in plan["slots"].get(target, {}).get(target_task, []):
                raise ValueError(f"{target} · {target_task}: участник уже назначен.")

        check(new, day, task)
        if kind == "add":
            if len(current) >= _maximum(role):
                if role.get("requires_any"):
                    raise ValueError("Нужен ровно один ответственный. Используйте замену.")
                if operation.get("over_limit") is not True:
                    raise ValueError("Подтвердите добавление сверх лимита.")
            current.append(new)
        else:
            if swap:
                other = operation.get("other_day")
                other_task = operation.get("other_task", task)
                # Legacy servers only understand same-task swaps and ignore extra fields.
                if (kind == "swap_tasks") != (other_task != task):
                    raise ValueError("Проверьте выбранные для обмена задачи.")
                if other not in plan["dates"] or (other == day and other_task == task):
                    raise ValueError("Для обмена выберите другую дату или задачу этого графика.")
                if (not isinstance(other_task, str) or task not in active_tasks
                        or other_task not in active_tasks):
                    raise ValueError("Для обмена выберите действующие задачи этого графика.")
                if kind == "swap_tasks" and operation.get("confirm_cross_task") is not True:
                    raise ValueError("Подтвердите обмен между разными задачами.")
                other_keys = list(plan["slots"].get(other, {}).get(other_task, []))
                if current.count(old) != 1 or other_keys.count(new) != 1:
                    raise ValueError("Проверьте оба назначения для обмена.")
                check(old, other, other_task)
                other_keys[other_keys.index(new)] = old
                if other == day:
                    changes[other_task] = other_keys
                else:
                    _set_slots(plan, other, {other_task: other_keys})
            current[current.index(old)] = new
    _set_slots(plan, day, changes)


def _options(registry, db, plan):
    return {f"{opt['day']}:{opt['task']}": opt for opt in
            schedule_plan.draft_replacement_options(registry, plan, connection=db)}


def _transfer(plan, options, operation):
    day = operation.get("day")
    choices = operation.get("choices", {})
    selected = {key: opt for key, opt in options.items() if day is None or day == opt["day"]}
    conflicts = {key for key, opt in selected.items() if opt["conflict"]}
    if (not selected or not isinstance(choices, dict) or set(choices) != conflicts
            or any(value not in ("keep", "replace") for value in choices.values())):
        raise ValueError("Проверьте дату и выберите вариант для каждого расхождения.")
    for key, opt in selected.items():
        if choices.get(key) == "keep":
            continue
        if opt["error"]:
            raise ValueError(opt["error"])
        _assign(plan, opt["day"], opt["task"], opt["proposed"], opt["offsets"])


def _approved_aliases(plan, people):
    """Rebase the editor's copy only. A new namesake can change every slot's roster key."""
    resolved = schedule_plan.approved_assignment_people(plan, people)
    return {
        key: person["key"] for (_, _, key), person in resolved.items()
        if key != person["key"]
    }


def _with_draft_history(plan, shown):
    history = plan.get("last_served")
    if history:
        # A reused name can represent different accounts on different duties.
        # Never copy a single historical date to multiple possible owners.
        targets = {}
        for day, tasks in plan["slots"].items():
            for task, keys in tasks.items():
                for key, target in zip(keys, shown["slots"][day][task], strict=True):
                    if key in history:
                        targets.setdefault(key, set()).add(target)
        for item in plan.get("editor_owners") or ():
            if item["telegram_id"]:
                former = schedule_plan._unlinked_one_off(item)
                if former in history:
                    day, task, key = item["sunday"], item["task"], item["key"]
                    keys = plan["slots"].get(day, {}).get(task, [])
                    if key in keys:
                        targets.setdefault(former, set()).add(shown["slots"][day][task][keys.index(key)])
        translated = {}
        for key, value in history.items():
            owners = targets.get(key, {key})
            if len(owners) == 1:
                owner = next(iter(owners))
                translated[owner] = max(translated.get(owner, ""), value)
        shown["last_served"] = translated
    return shown


def _draft_view(stored, people):
    """Only change the working keys. The approved slots and frozen dates are immutable."""
    plan = deepcopy(stored)
    if not stored.get("editor_draft"):
        return plan
    owners = stored.get("editor_owners")
    # Drafts saved before owner snapshots can still recover retained exceptions.
    if owners is None:
        working = {"slots": plan["slots"], "days": plan["days"]}
        plan.update(schedule_plan.rekey_assignments(working, _approved_aliases(stored, people)))
        return _with_draft_history(stored, plan)
    # A Telegram edit may explicitly assign a reused name to a different
    # account on one date or duty while the other slots retain the old owner.
    resolved = schedule_plan.approved_assignment_people({"approved_one_off": owners}, people)
    aliases = {(day, task, key): person["key"] for (day, task, key), person in resolved.items()
               if key != person["key"] and key in stored["slots"].get(day, {}).get(task, ())}
    if aliases:
        day_keys = {}
        for item in plan["editor_owners"]:
            slot = item["sunday"], item["task"], item["key"]
            item["key"] = aliases.get(slot, item["key"])
        for (day, task, key), target in aliases.items():
            day_keys[day, key] = target
            day_keys[day, task_day_key(key, task)] = task_day_key(target, task)
        for day, tasks in plan["slots"].items():
            for task, keys in tasks.items():
                tasks[task] = [aliases.get((day, task, key), key) for key in keys]
        for day, offsets in plan["days"].items():
            plan["days"][day] = {day_keys.get((day, key), key): value for key, value in offsets.items()}
    return _with_draft_history(stored, plan)


def _approved(registry, db, plan, people):
    source = {**plan, "slots": deepcopy(plan.get("approved") or {}),
              "days": deepcopy(plan["approved_days"]), "dates": sorted(plan.get("approved") or {}),
              "approved_slot_days": deepcopy(plan["approved_slot_days"]),
              "approved_fixed_days": deepcopy(plan["approved_fixed_days"]),
              "tasks": plan["approved_tasks"] or plan["tasks"]}
    options = _options(registry, db, source)
    aliases = _approved_aliases(source, people)
    source = schedule_plan.rekey_assignments(source, aliases)
    for opt in options.values():
        if not opt["error"]:
            # Rebase only retained assignees. Substitutes already have current
            # roster keys, even when a departed member used to own that key.
            proposed = [
                aliases.get(key, key) if key == old else key
                for old, key in zip(opt["current"], opt["proposed"], strict=True)
            ]
            _assign(source, opt["day"], opt["task"], proposed, opt["offsets"])
            continue
        # A substitute outside the roster is still on the effective schedule.
        # Transfer rules may reject that person, but the original assignee is no longer serving.
        day, task = opt["day"], opt["task"]
        try:
            effective = schedule_plan._effective_plan_assignments(
                registry, plan, people, keyed=True, source_sunday=day, connection=db,
            )
            # A replacement can merge fixed and flexible assignments on the
            # same date. Keep the full period if a flexible slot survives.
            windows = list(opt["current_windows"])
            if windows:
                names = {p["key"]: p["name"] for p in people}
                sources = [names.get(key, schedule_plan.assignment_name(key)) for key in windows]
                flexible = schedule_plan._effective_plan_assignments(
                    registry, {**plan, "approved": {day: {task: windows}}}, people,
                    keyed=True, source_sunday=day, connection=db, replacement_sources={task: sources},
                )
        except AssignmentFieldResolutionError:
            # Keep the approved slot visible. The option error blocks copying
            # this ambiguous replacement into a new draft.
            continue
        dates = {key: (moment - date.fromisoformat(day)).days
                 for moment, tasks in effective.items() for key in tasks.get(task, [])}
        if windows:
            ranged = {key for tasks in flexible.values() for key in tasks.get(task, [])}
            source["approved_slot_days"].setdefault(day, {})[task] = dates
            source["approved_fixed_days"].setdefault(day, {})[task] = {
                key: offset for key, offset in dates.items() if key not in ranged
            }
        _assign(source, day, task, list(dates), dates)
    return source, [opt["error"] for opt in options.values() if opt["error"]]


def publication_status(registry, service, month, plan, *, connection=None):
    if connection is None:
        with registry._connection(notify=False) as db:
            return publication_status(registry, service, month, plan, connection=db)
    db = connection
    result = {"telegram": None, "max": None}
    if service["group_chat_id"] is not None:
        result["telegram"] = "Ещё не отправляли"
        if plan and plan["message_ids"] and not plan["moved"]:
            result["telegram"] = (
                "Действующая версия" if plan["approved_at"] and
                plan["telegram_approved_at"] == plan["approved_at"] and not plan["publication_stale"]
                else "Предыдущая версия"
            )
    if service["max_chat_id"] is not None:
        row, failed = registry.editor_max_delivery(db, service["id"], month, service["max_chat_id"])
        result["max"] = "Ещё не отправляли"
        if failed or (row and (row["rejected"] or row["next_part"] < 0)):
            result["max"] = "Ошибка отправки"
        elif row and (row["parts_json"] is not None or row["replacement_json"] is not None):
            result["max"] = "В очереди"
        elif row and row["next_part"] > 0:
            current = plan and plan["approved_at"] and row["schedule_approved_at"] == plan["approved_at"]
            if not current and row["schedule_approved_at"] is None and plan and plan.get("approved"):
                # Legacy completed deliveries had no approval timestamp. Compare their saved content.
                old = registry.max_schedule_publication(service["id"], month, connection=db)
                if old:
                    signature, _, _ = registry._max_replacement_snapshot(
                        db, service["id"], month, previous_signature=old["signature"],
                    )
                    current = signature == old["signature"].partition(":")[0]
            result["max"] = (
                "Действующая версия" if current and not row["schedule_notes_stale"] else "Предыдущая версия"
            )
    return result


def _answer(summary, plan, person, day, task):
    if summary is None:
        return "Без опроса"
    key = person["key"]
    if key not in summary.available:
        return "Нет ответа"
    actual = date.fromisoformat(day) + timedelta(days=schedule_plan.slot_offset(plan, person, day, task) or 0)
    blocked = summary.unavailable.get(key, ())
    if actual in blocked or (actual, task) in blocked:
        return "Не может"
    return "Может" if schedule_plan._selected_slot(summary, key, day, task, actual) else "Не может"


def _period(plan, by_key, day, role, key, *, frozen):
    task = role["name"]
    person = by_key.get(key) or {"key": key}
    offset = schedule_plan.specified_slot_offset(plan, person, day, task)
    if frozen:
        snapshot = plan["approved_slot_days"].get(day, {}).get(task, {})
        if key in snapshot:
            fixed = plan["approved_fixed_days"].get(day, {}).get(task, {})
            offset = snapshot[key] if not role.get("window") or key in fixed else None
    default = role.get("default_day") or 0
    start, end = (role.get("window") or (default, default)) if offset is None else (offset, offset)
    sunday = date.fromisoformat(day)
    start, end = (sunday + timedelta(days=n) for n in (start, end))
    return f"{start:%d.%m}" if start == end else f"{start:%d.%m}–{end:%d.%m}"


def _periods(plan, by_key, names, *, frozen):
    days, person_periods = {}, {}
    for day in plan["dates"]:
        days[day], person_periods[day] = {}, {}
        for role in plan["tasks"]:
            task = role["name"]
            periods = {
                key: _period(plan, by_key, day, role, key, frozen=frozen)
                for key in plan["slots"].get(day, {}).get(task, [])
            }
            person_periods[day][task] = periods
            if not periods:
                days[day][task] = _period(plan, by_key, day, role, None, frozen=frozen)
            elif len(set(periods.values())) == 1:
                days[day][task] = next(iter(periods.values()))
            else:
                days[day][task] = ", ".join(
                    f"{names.get(key, key)} — {period}" for key, period in periods.items()
                )
    return days, person_periods


def _preferred_links(catalog, active_tasks):
    """Translate current preferred links to the task labels saved in the draft."""
    links = {item["name"]: item["requires_any"] for item in catalog
             if item.get("dependency_mode") == "preferred" and item.get("requires_any")}
    return {
        task: [anchor for anchor, name in active_tasks.items() if name in links[current]]
        for task, current in active_tasks.items() if current in links
    }


def _validate(registry, db, plan, people, summary, bundles, settings, served, names, preferred):
    issues = []
    by_key = {person["key"]: person for person in people}

    def issue(text, day="", task="", *, error=False):
        if not day:
            prefix = text.partition(":")[0]
            day, _, task = prefix.partition(" · ")
            if day not in plan["dates"]:
                day = task = ""
        item = {"day": day, "task": task, "text": text, "level": "error" if error else "warning"}
        if item not in issues:
            issues.append(item)

    dependency_warnings = []
    try:
        dependency_warnings = registry.task_assignment_warnings(
            plan["service_id"], plan["slots"], complete=True, month=plan["month"],
            days=plan["days"], connection=db, approved_slot_days=schedule_plan.approved_slot_days(plan, people),
            editor_override=True,
        )
        for warning in dependency_warnings:
            # Keep the original warning for server confirmation. The roster
            # check below formats each person's qualification exactly once.
            if not isinstance(warning, EditorQualificationWarning):
                issue(warning)
    except ValueError as exc:
        for error in str(exc).splitlines():
            issue(error, error=True)

    for day in plan["dates"]:
        for role in plan["tasks"]:
            task = role["name"]
            keys = plan["slots"].get(day, {}).get(task, [])
            busy = schedule_plan.busy_on(plan, day, task, bundles)
            prefix = f"{day} · {task}: "
            if day in role.get("skip_dates", ()):
                if keys:
                    issue(prefix + "задача не нужна.", day, task, error=True)
                continue
            minimum = role.get("needed", 1)
            if len(keys) < minimum and not role.get("requires_any"):
                issue(prefix + f"не хватает ответственных ({len(keys)} из {minimum}).", day, task)
            if len(keys) > _maximum(role):
                issue(prefix + "превышен максимум.", day, task, error=bool(role.get("requires_any")))
            if len(set(keys)) != len(keys):
                issue(prefix + "человек назначен дважды.", day, task, error=True)
            # Advisory only. Compare the resulting day, regardless of which side was edited.
            if task in preferred:
                assigned = plan["slots"].get(day, {})
                team = {key for anchor in preferred[task] for key in assigned.get(anchor, [])}
                for key in keys:
                    if key not in team:
                        issue(f"⚠️ {date.fromisoformat(day):%d.%m} · {task}. "
                              f"{names[key]} не входит в смену. Связь желательная.", day, task)
            for key in keys:
                person = by_key.get(key)
                name = names[key]
                if not person or not person["in_roster"]:
                    issue(prefix + f"«{name}» нет в составе служения.", day, task, error=True)
                    continue
                if task not in person["tasks"]:
                    issue(prefix + f"у «{name}» нет допуска к задаче.", day, task)
                if key in busy:
                    issue(prefix + f"«{name}» занят на задаче «{busy[key]}».", day, task)
                answer = _answer(summary, plan, person, day, task)
                if answer in ("Не может", "Нет ответа"):
                    issue(prefix + f"«{name}» — {answer.lower()}.", day, task)
    for person in people:
        key = person["key"]
        minimum, maximum = person["month_limit"] or (settings["month_min"], settings["month_max"])
        load = len(served.get(key, ()))
        if (person["tasks"] or load) and (load < minimum or (maximum is not None and load > maximum)):
            issue(f"У «{names[key]}» назначений за месяц вне лимита — {load}.")
    for warning in together_approval.check_plan(registry, plan).warnings:
        issue(warning)
    return issues, dependency_warnings


def _people(plan, people, summary, served):
    result = []
    counts = {}
    tasks = [role["name"] for role in plan["tasks"]]
    for person in people:
        answers = {}
        answers_by_task = {}
        for day in plan["dates"]:
            values = {task: _answer(summary, plan, person, day, task) for task in tasks}
            answers_by_task[day] = values
            # Keep the daily summary for already open editor tabs.
            if values:
                answers[day] = (next(iter(values.values())) if len(set(values.values())) == 1
                                else ", ".join(f"{task} — {answer.lower()}" for task, answer in values.items()))
        name = person["name"]
        counts[name] = counts.get(name, 0) + 1
        if person["key"] != name:
            name = f"{name} · №{counts[name]}"
        result.append({"key": person["key"], "name": name, "tasks": person["tasks"],
                       "in_roster": person["in_roster"], "load": len(served.get(person["key"], ())),
                       "answers": answers, "answers_by_task": answers_by_task})
    return result


def _transfers(plan, options):
    results = []
    for key, opt in options.items():
        original = plan["approved"][opt["day"]][opt["task"]]
        pair = next(((a, b) for a, b in zip(original, opt["proposed"]) if a != b), ("", ""))
        results.append({"id": key, "old": pair[0], "new": pair[1], "original": original, **{
            field: opt[field] for field in (
                "day", "task", "current", "proposed", "conflict", "error",
                "current_dates", "proposed_dates", "current_windows", "proposed_windows",
            )
        }})
    return results


def _assignment_dates(plan, people, *, frozen):
    """Use the date of the assignment, keeping its Sunday for navigation."""
    unique, slots = {}, {}
    for day, tasks in plan["slots"].items():
        sunday = date.fromisoformat(day)
        for task, keys in tasks.items():
            saved = plan["approved_slot_days"].get(day, {}).get(task, {}) if frozen else {}
            for key in keys:
                offset = saved.get(key)
                if offset is None:
                    offset = schedule_plan.slot_offset(plan, people.get(key, {"key": key}), day, task)
                actual = (sunday + timedelta(days=offset or 0)).isoformat()
                unique.setdefault(key, set()).add(actual)
                slots.setdefault(day, {}).setdefault(task, {})[key] = actual
    return {key: sorted(days) for key, days in unique.items()}, slots


def _excel_calendar(db, service_id, month):
    """Display-only dates for approved Excel slots missing a saved account.

    Require agreement between the roster and task contact as of approval.
    Never promote this evidence to a delivery, archive or assignment owner.
    """
    return db.execute("""
        SELECT m.membership_id, a.starts_on
        FROM plans p JOIN plan_heads h USING(plan_id)
        JOIN assignments a ON a.version_id=h.version_id AND a.service_id=p.service_id
        JOIN plan_versions v ON v.version_id=h.version_id
        JOIN identity_operations op ON op.operation_id=v.operation_id
        JOIN service_members b ON b.service_id=p.service_id AND b.name=a.person_key
        JOIN responsible_contacts c ON c.service_id=b.service_id AND c.name=b.name
          AND c.telegram_id=b.telegram_id AND c.task=a.task_name AND c.issue_id=a.issue_id
        JOIN user_accounts u ON u.provider='telegram' AND u.valid_to IS NULL
          AND u.external_id=CAST(b.telegram_id AS TEXT)
        JOIN memberships m ON m.service_id=p.service_id AND m.user_id=u.user_id
          AND m.local_name=b.name AND m.state='active'
        JOIN membership_issues l ON l.service_id=m.service_id AND l.membership_id=m.membership_id
          AND l.issue_id=a.issue_id AND l.origin='contact'
        WHERE p.service_id=? AND h.kind='approved'
          -- Later recalculations can change the working source without replacing the approval.
          AND (op.origin='excel' OR (v.baseline=1 AND EXISTS (
              SELECT 1 FROM plan_versions d
              WHERE d.operation_id=v.operation_id AND d.plan_id=p.plan_id AND d.kind='draft'
                AND json_extract(d.source_json,'$.source')='excel'
          )))
          AND a.starts_on BETWEEN ? || '-01' AND ? || '-31'
          AND a.resolution='review' AND a.telegram_id IS NULL AND a.exceptions_json IS NULL
          AND julianday(b.updated_at)<=julianday(json_extract(v.source_json,'$.approved_at'))
          AND julianday(c.updated_at)<=julianday(json_extract(v.source_json,'$.approved_at'))
          AND NOT EXISTS (
              SELECT 1 FROM identity_sources x WHERE x.service_id=p.service_id
                AND x.source_table IN ('service_members','responsible_contacts')
                AND json_extract(x.source_json,'$.name')=b.name
                AND (x.membership_id IS NOT m.membership_id OR x.account_id IS NOT u.account_id)
          )
          AND NOT EXISTS (
              SELECT 1 FROM replacements r WHERE r.assignment_id=a.assignment_id
                AND r.retired_by IS NULL AND r.historical=0
          )
    """, (service_id, month, month))


def _calendar_load(registry, db, service_id, month, people, plan, cards, *, draft):
    """Count calendar days, including duties shifted across the Sunday month's boundaries."""
    from .service_registry import ReplacementResolutionError
    first = date.fromisoformat(month + "-01")
    previous = (first - timedelta(days=1)).replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    by_key = {person["key"]: person for person in people}
    dates, slots = _assignment_dates(plan, by_key, frozen=not draft)
    current = {key: {day for day in days if day.startswith(month)} for key, days in dates.items()}
    prior = {}
    if db.projected:
        # The edited month comes from the live draft, including unsaved edits.
        # Only verified owners can contribute days from earlier approvals.
        prev_month = previous.strftime("%Y-%m")
        snapshot = registry.get_schedule_plan(service_id, prev_month, connection=db)
        known = snapshot is not None and snapshot["approved"] is not None
        history = {}
        earlier, _ = schedule_plan.membership_calendar(db, service_id, prev_month, by_issue=history)
        if service_id == "assembly" and assembly.has_issue_ids(db):
            roles = db.execute("SELECT name,issue_id FROM service_tasks WHERE service_id=?", (service_id,)).fetchall()
            for card in cards:
                card["task_history"] = {name: sorted(history.get((card.get("membership_id"), issue), ()))
                                        for name, issue in roles}
        for mid, raw in _excel_calendar(db, service_id, prev_month):
            earlier.setdefault(mid, set()).add(date.fromisoformat(raw))
        shifted, _ = schedule_plan.membership_calendar(db, service_id, month, exclude_source=month)
        for card in cards:
            mid = card.get("membership_id")
            if mid in earlier:
                prior[card["key"]] = {day.isoformat() for day in earlier[mid]}
            if mid in shifted:
                current.setdefault(card["key"], set()).update(day.isoformat() for day in shifted[mid])
    else:
        known = False
        for start in ((previous - timedelta(days=1)).replace(day=1), previous, first, following):
            snapshot = registry.get_schedule_plan(service_id, start.strftime("%Y-%m"), connection=db)
            if not snapshot or snapshot["approved"] is None:
                continue
            known |= start == previous
            # Replacements belong to a Sunday, even if the same task from
            # two different weeks falls on the same calendar date.
            for source in snapshot["approved"]:
                sunday = date.fromisoformat(source)
                if sunday + timedelta(days=6) < previous or sunday - timedelta(days=6) >= following:
                    continue
                if start == first and sunday - timedelta(days=6) >= first:
                    continue
                resolved = {}
                try:
                    assignments = schedule_plan._effective_plan_assignments(
                        registry, snapshot, people, keyed=True, connection=db, source_sunday=source,
                        replacement_people=resolved, overview_warnings={},
                    )
                except (ReplacementResolutionError, AssignmentFieldResolutionError):
                    # An ambiguous legacy week must not prevent editing a different month.
                    continue
                for moment, tasks in assignments.items():
                    if previous <= moment < first:
                        target = prior
                    elif first <= moment < following and start != first:
                        target = current
                    else:
                        continue
                    for keys in tasks.values():
                        for key in keys:
                            person = resolved.get(key) or by_key.get(key)
                            if person and person["key"] in by_key and person.get("in_roster"):
                                target.setdefault(person["key"], set()).add(moment.isoformat())

    def ordered(mapping):
        return {key: sorted(days) for key, days in mapping.items() if days}

    return ordered(current), ordered(prior) if known or prior else None, slots


def _attach_memberships(db, service_id, cards, by_key):
    if not db.projected:
        return
    # Resolve verified accounts independently of the visible spelling. For
    # unbound rows only the current source in this service can identify a card.
    owners = {}
    for mid, account, source_key in db.execute(
        "SELECT m.membership_id,a.external_id,x.source_key FROM memberships m "
        "JOIN identity_sources x USING(service_id,membership_id,user_id) "
        "LEFT JOIN user_accounts a ON x.account_id=a.account_id AND m.user_id=a.user_id "
        "WHERE m.service_id=? AND m.state='active' AND x.retired_at IS NULL "
        "AND ((a.provider='telegram' AND a.valid_to IS NULL) OR "
        "(x.account_id IS NULL AND x.source_table='service_members')) "
        "AND NOT EXISTS (SELECT 1 FROM identity_review r WHERE r.source_id=x.source_id "
        "AND r.resolved_at IS NULL AND r.reason!='no_verified_account')",
        (service_id,),
    ):
        key = int(account) if account else json.loads(source_key)[0]
        owners.setdefault(key, set()).add(mid)
    for card in cards:
        person = by_key.get(card["key"])
        if person and person["in_roster"]:
            candidates = owners.get(person["telegram_id"] or person["name"], set())
            if len(candidates) == 1:
                card["membership_id"] = next(iter(candidates))


class _EditorSnapshot:
    """Inputs for one editor revision, read under the caller's transaction."""

    def __init__(self, registry, db, actor, service_id, month, *, scoped=False):
        self.scopes = None
        try:
            registry.require_active_service_editor(actor, service_id, connection=db)
        except PermissionError:
            if not scoped or service_id != "assembly" or not db.execute(
                "SELECT 1 FROM services WHERE id='assembly' AND enabled=1 AND archived=0"
            ).fetchone():
                raise
            self.scopes = assembly.allowed(db, actor)
            if not self.scopes:
                raise
        self.registry, self.db, self.month = registry, db, month
        self.service = registry.editor_service(db, service_id)
        self.settings = registry.get_readiness_settings(service_id, connection=db)
        self.stored = registry.get_schedule_plan(service_id, month, connection=db)
        self.people = registry.readiness_people(service_id, connection=db)
        self.run = registry.get_readiness_run(service_id, month, connection=db)
        self.summary = (readiness.summarize(registry, self.run, with_plan=False, include_unqualified=True)
                        if self.run and self.run["status"] != "skipped" else None)
        self.catalog = registry.list_service_tasks(service_id, connection=db)

    def poll_counts(self):
        eligible = {person["key"] for person in self.people if person["tasks"]}
        answers = self.summary.answered if self.summary else ()
        return len(eligible.intersection(answers)), len(eligible)

    def version(self):
        registry, db, month = self.registry, self.db, self.month
        service_id = self.service["id"]
        # A re-created roster entry or task can have the same visible fields.
        # Bind the open editor to the actual catalog owners, including unlinked people.
        owners = []
        if db.projected:
            owners = [tuple(row) for row in db.execute(
                "SELECT source_table,source_key,user_id,membership_id,issue_id,account_id "
                "FROM identity_sources WHERE service_id=? AND retired_at IS NULL "
                "AND source_table IN ('service_members','responsible_contacts','service_tasks','services') "
                "ORDER BY source_table,source_key", (service_id,),
            )]
        # A delivery retry after closing the poll cannot change the approved schedule.
        poll = {key: value for key, value in self.run.items()
                if key not in ("poll_stopped", "result_sent", "closed_announced")} if self.run else None
        return registry.schedule_plan_version({
            **({"programme": (assembly.permissions(db), getattr(registry, "schedule_source_key", None),
                               schedule_plan._saved_schedule_notes(registry, service_id, connection=db))}
               if service_id == "assembly" else {}),
            "calendar": task_calendar.revision(db, service_id), "owners": owners,
            "service": self.service, "month": month, "settings": self.settings, "plan": self.stored,
            "people": self.people, "catalog": self.catalog, "poll": poll,
            "answers": self.summary.answered if self.summary else {},
            "replacements": registry.schedule_replacement_version(service_id, connection=db),
            "together": {key: registry.together_approval_revision(service_id, key, connection=db)
                         for key in together_approval._source_months(month)},
        })


def require_editor_version(registry, actor, service_id, month, expected, *, connection=None):
    """Check permissions and the same snapshot used for preview, including inside a locked write."""
    if connection is None:
        with registry._connection(notify=False) as db:
            db.execute("BEGIN")
            return require_editor_version(registry, actor, service_id, month, expected, connection=db)
    snapshot = _EditorSnapshot(registry, connection, actor, service_id, month)
    if snapshot.version() != expected:
        raise EditorConflict("График изменился. Обновите данные и сравните правки.")
    if connection.projected:
        from .identity_plans import require_current_tasks
        plan = snapshot.stored
        if plan and plan["approved"]:
            require_current_tasks(connection, service_id, month,
                                  (task for tasks in plan["approved"].values() for task in tasks))


def _execute(registry, db, actor, service_id, month, payload):
    action = payload["action"]
    operations = payload.get("operations", [])
    if (not isinstance(operations, list) or len(operations) > 256
            or any(not isinstance(op, dict) for op in operations)
            or (operations and action in ("load", "create", "picture", "history"))):
        raise ValueError("Проверьте список правок.")
    if action == "history":
        from .editor_history import history
        registry.require_active_service_editor(actor, service_id, connection=db)
        return history(db, service_id, month, payload.get("before", 0))
    snapshot = _EditorSnapshot(registry, db, actor, service_id, month,
                               scoped=action in ("load", "preview", "save", "suggest"))
    scopes = snapshot.scopes
    service, settings, stored = snapshot.service, snapshot.settings, snapshot.stored
    people, run, summary, catalog = snapshot.people, snapshot.run, snapshot.summary, snapshot.catalog
    token = snapshot.version()
    approved_view = action == "load" and payload.get("approved_view") is True
    if (action != "load" or approved_view) and payload.get("version") != token:
        raise EditorConflict("График изменился. Обновите данные и сравните правки.")
    if action in ("grant", "suggest") and service_id != "assembly":
        raise PermissionError
    if action == "grant":
        assembly.grant(db, actor, registry, payload)
        return _execute(registry, db, actor, service_id, month, {"action": "load"})
    poll_open = bool(run and run["status"] == "open")
    if "stop_poll" in payload and (action != "approve" or not poll_open):
        raise ValueError("Остановить опрос можно при утверждении графика с открытым опросом.")
    if action in editor_settings.READS + editor_settings.WRITES:
        result = editor_settings.handle(registry, db, actor, service, month, stored, settings, people, payload)
        if action == "poll_save":
            # Service windows update draft tasks, and personal days can mark
            # current approvals for republication in this same transaction.
            snapshot.stored = registry.get_schedule_plan(service_id, month, connection=db)
            snapshot.people = registry.readiness_people(service_id, connection=db)
        return {**result, "version": snapshot.version() if action in editor_settings.WRITES else token}
    if action == "template":
        settings.update(registry.set_readiness_settings(
            actor, service_id, plan_common_template=payload.get("template"), connection=db,
        ))
        token = snapshot.version()

    result = {
        "version": token, "service": {"id": service_id, "name": service["name"]}, "month": month,
        "status": "empty", "has_approved": False, "tasks": [], "dates": [], "slots": {}, "days": {},
        "person_periods": {}, "approved_person_periods": {},
        "approved": {}, "approved_days": {}, "people": [], "errors": [], "warnings": [], "issues": [], "changes": [],
        "transfers": [], "template": settings["plan_common_template"], "source": None,
        "publication_format": service["schedule_publication_format"],
        "publication_view": {k: service["schedule_publication_" + k] for k in ("format", "update", "switch")},
        "publication": publication_status(registry, service, month, stored, connection=db),
        "poll_open": poll_open,
    }
    if service_id == "assembly":
        result["scopes"] = scopes
    result["publication_view"]["show_changes"] = bool(service["schedule_publication_show_changes"])
    result["publication_heading"] = (
        "updated" if schedule_plan.publication_is_update(registry, service, stored, connection=db) else "initial"
    )
    if poll_open:
        answered, total = snapshot.poll_counts()
        result.update(
            poll_answered=answered, poll_total=total,
            poll_deadline=readiness.local_text(run["deadline"], ZoneInfo("Europe/Moscow")) if run["deadline"] else None,
        )
    read_only = not plan_current(run, stored) and stored is not None and stored["approved"] is not None
    if approved_view:
        if not stored or stored["approved"] is None:
            raise EditorConflict("Утверждённый график изменился. Обновите данные.")
        read_only = True
    if read_only and action in ("load", "picture", "template") and not operations:
        result["read_only"] = True
    elif not plan_current(run, stored):
        if action in ("load", "template") and not operations:
            return result
        if stored is not None:
            raise EditorConflict("Обновите график после завершения опроса.")
        raise ValueError("Сначала составьте график через бота.")

    if action == "picture":
        png = schedule_plan.plan_png(registry, stored, working=stored["draft_changed"] and not read_only)
        return {"png": base64.b64encode(png).decode("ascii")}

    by_key = {person["key"]: person for person in people}
    bundles = readiness.week_bundles(registry, service_id, people, connection=db)
    approved, unavailable = _approved(registry, db, stored, people)
    draft = stored["draft_changed"] and not read_only
    if action == "create":
        if draft or stored["approved"] is None:
            raise ValueError("Создать черновик можно только из действующего графика.")
        if unavailable:
            raise ValueError(unavailable[0])
        draft = True
        plan = {**stored, "slots": deepcopy(approved["slots"]), "days": deepcopy(approved["days"])}
    elif draft:
        plan = _draft_view(stored, people)
    elif operations or action in ("save", "approve"):
        raise ValueError("Сначала создайте черновик.")
    else:
        plan = approved

    active_tasks = _active_tasks(plan, catalog, service)
    if scopes is not None:
        scopes = ([label for label, current in active_tasks.items() if current in scopes]
                  + [part for part in (assembly.MAIN, assembly.SECOND) if part in scopes])
        if not scopes:
            raise PermissionError
        result["scopes"] = scopes
    programme = assembly.read(registry, db, plan, draft) if service_id == "assembly" else {}
    modified = set()
    for operation in operations:
        if scopes is not None and (operation.get("op") not in ("add", "remove", "replace", "programme")
                                   or operation.get("task") not in scopes):
            raise PermissionError
        if operation.get("op") == "programme":
            day, section = operation.get("day"), operation.get("task")
            if not draft or day not in programme or section not in (assembly.MAIN, assembly.SECOND):
                raise ValueError("Выберите дату и раздел черновика.")
            programme[day][section] = assembly.entries(operation.get("items"), section, active_tasks)
            modified.add(day)
        elif operation.get("op") == "transfer":
            _transfer(plan, _options(registry, db, plan), operation)
        else:
            _edit(plan, operation, by_key, active_tasks)

    if action == "suggest":
        target = payload.get("task")
        if not draft or (scopes is not None and target not in scopes):
            raise PermissionError
        if target is not None and target not in active_tasks:
            raise ValueError("Выберите активную задачу.")
        return {"operations": assembly.suggest(registry, plan, run, programme, target,
                                               payload.get("redo") is True, active_tasks)}
    if summary and summary.reverse_poll and run["options"]:
        weeks = tuple(map(date.fromisoformat, plan["dates"]))
        # Manual assignments can include tasks outside the person's qualifications.
        tasks = [role["name"] for role in plan["tasks"]]
        candidates = {key: {**person, "tasks": tasks} for key, person in by_key.items()}
        actual = {
            (week, task, key): week + timedelta(days=schedule_plan.slot_offset(
                plan, person, week.isoformat(), task,
            ) or 0)
            for week in weeks for key, person in by_key.items() for task in tasks
        }
        summary.unavailable = readiness._excluded_slot_availability(summary, candidates, weeks, actual, run["options"])

    served = schedule_plan.served_days(plan, people)
    editor_people = _editor_people(people, active_tasks)
    cards = _people(plan, editor_people, summary, served)
    missing = {key for snapshot in (plan, approved) for tasks in snapshot["slots"].values()
               for keys in tasks.values() for key in keys if key not in by_key}
    for key in sorted(missing):
        cards.append({"key": key, "name": schedule_plan.assignment_name(key), "tasks": [],
                      "in_roster": False, "load": len(served.get(key, ())), "answers": {}})
    names = {card["key"]: card["name"] for card in cards}
    issues, dependencies = _validate(
        registry, db, plan, editor_people, summary, bundles, settings, served, names,
        _preferred_links(catalog, active_tasks),
    ) if draft else ([], [])
    errors = [item["text"] for item in issues if item["level"] == "error"]
    warnings = [item["text"] for item in issues if item["level"] == "warning"]
    if action == "approve":
        if poll_open and type(payload.get("stop_poll")) is not bool:
            raise ValueError("Выберите, остановить опрос или оставить его открытым.")
        if errors:
            raise ValueError(errors[0])
        if warnings != payload.get("acknowledged_warnings", []):
            raise ValueError("Проверьте и подтвердите все предупреждения.")

    if action in ("create", "save", "approve"):
        if modified:
            changes = json.loads(plan.get("programme_draft_json") or "{}")
            changes.update({day: programme[day] for day in modified})
            db.execute("UPDATE schedule_plans SET programme_draft_json=? WHERE service_id=? AND month=?",
                       (json.dumps(changes, ensure_ascii=False), service_id, month))
        registry.save_editor_draft(db, plan, people, edited=action != "approve" or bool(operations))
        registry._audit(db, actor, "schedule_editor_" + action, service_id, {
            "month": month, "source": "web", "origin": schedule_plan.plan_source_mode(plan),
            **({"programme_dates": sorted(modified)} if modified else {}),
            "changes": _changes(stored["slots"], plan["slots"]),
            "before_days": stored["days"], "after_days": plan["days"],
        })
        snapshot.stored = registry.get_schedule_plan(service_id, month, connection=db)
        if action == "approve":
            snapshot.stored = registry.approve_schedule_without_publication(
                actor, service_id, month, expected_version=registry.schedule_plan_version(snapshot.stored),
                acknowledged_warnings=dependencies, connection=db,
                expected_editor_version=snapshot.version(), editor_warnings=warnings,
            )
            approved, draft, unavailable = snapshot.stored, False, []
            if payload.get("stop_poll"):
                # Explicit approval already shows the result. Only retry closing the poll in chat.
                if not registry.close_readiness_run(run["id"], connection=db, skip_result=True):
                    raise EditorConflict("Опрос уже завершён. Обновите данные.")
                snapshot.run = registry.get_readiness_run(service_id, month, connection=db)
                result["poll_open"] = False
            issues, warnings = [], []
        plan = stored = snapshot.stored
        result.update(version=snapshot.version(),
                      publication=publication_status(registry, service, month, stored, connection=db))

    roles = schedule_plan.display_tasks(plan)
    approved_days, approved_person_periods = _periods(approved, by_key, names, frozen=True)
    person_periods = approved_person_periods
    days = approved_days
    if draft:
        days, person_periods = _periods(plan, by_key, names, frozen=False)
    _attach_memberships(db, service_id, cards, by_key)
    current_dates, previous_dates, slot_dates = _calendar_load(
        registry, db, service_id, month, people, plan, cards, draft=draft,
    )
    for card in cards:
        card["load"] = len(current_dates.get(card["key"], ()))
    result.update(
        current_dates=current_dates, slot_dates=slot_dates,
        previous_dates=previous_dates,
        status="draft" if draft else "approved", has_approved=stored["approved"] is not None,
        source=schedule_plan.plan_source_mode(plan), people=cards, dates=plan["dates"],
        tasks=[{"name": role["name"], "enabled": role["name"] in active_tasks,
                "skip_dates": role.get("skip_dates", []),
                "approved_skip_dates": next((t.get("skip_dates", []) for t in stored["approved_tasks"] or []
                                               if t["name"] == role["name"]), []),
                "needed": role.get("needed", 1), "max": _maximum(role),
                "strict_max": bool(role.get("requires_any")), "color": role.get("color")} for role in roles],
        slots=plan["slots"], approved=approved["slots"],
        days=days, approved_days=approved_days, person_periods=person_periods,
        approved_person_periods=approved_person_periods,
        errors=errors if draft else unavailable, warnings=warnings, issues=issues,
        changes=_changes(approved["slots"], plan["slots"], approved_days, days),
        transfers=_transfers(plan, _options(registry, db, plan)) if draft else [],
    )
    if service_id == "assembly":
        result["programme"] = programme
        result["options"], result["guests"] = assembly.catalogue(db, programme)
        if scopes is None:
            result["access_tasks"] = list(dict.fromkeys(active_tasks.values()))
            result["grants"] = {str(mid): tasks for mid, (_, tasks) in assembly.permissions(db).items()}
        else:
            result.update(transfers=[], template="", publication={})
    return result


def execute(registry, actor: int, service_id: str, month: str, payload: dict) -> dict:
    """Check permissions and every mutable input again inside the write transaction."""
    if type(actor) is not int or actor <= 0 or actor > 2**63 - 1:
        raise PermissionError("Нет доступа к служению.")
    if not isinstance(month, str) or len(month) != 7 or not isinstance(payload, dict):
        raise ValueError("Проверьте параметры графика.")
    date.fromisoformat(month + "-01")
    action = payload.get("action")
    reads = ("load", "preview", "suggest", "picture", "history", *editor_settings.READS)
    if action not in (*reads, "grant", "create", "save", "approve", "template", *editor_settings.WRITES):
        raise ValueError("Неизвестное действие редактора.")
    write = action not in reads
    with registry._connection(notify=False, actor=actor, origin="web_" + action) as db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        result = _execute(registry, db, actor, service_id, month, payload)
    if write:
        registry._notify_schedule_saved()
    return result

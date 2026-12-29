"""Private approval warnings against other services' published schedules."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class TogetherApproval:
    warnings: tuple[str, ...]
    revisions: dict[str, str | None]


def _member_keys(registry, service_id, people):
    # A contact outside the roster may share an unbound member's label.
    # Do not let the order of the contacts decide which person owns a pair.
    labels, unbound, by_id = {}, {}, {}
    for person in people:
        name, key = person["name"], person["key"]
        labels.setdefault(name, set()).add(key)
        if person.get("telegram_id"):
            by_id[person["telegram_id"]] = key
        else:
            unbound.setdefault(name, set()).add(key)
    keys = {label: next(iter(matches)) for label, matches in labels.items() if len(matches) == 1}
    for member in registry.list_service_members(service_id):
        label, account = member["name"], member.get("telegram_id")
        if account in by_id:
            keys[label] = by_id[account]
        elif not account and len(unbound.get(label, ())) == 1:
            keys[label] = next(iter(unbound[label]))
        elif account:
            keys.pop(label, None)
    return keys


def _days(assignments, key):
    return {day for day, tasks in assignments.items()
            if key is not None and any(key in people for people in tasks.values())}


def _dates(days):
    return ", ".join(day.strftime("%d.%m.%Y") for day in sorted(days)) or "нет назначений"


def _source_months(month):
    first = date.fromisoformat(month + "-01")
    return {(first - timedelta(days=1)).strftime("%Y-%m"), month,
            (first + timedelta(days=32)).strftime("%Y-%m")}


def _assignments(registry, plan, people, keys, *, draft=False):
    from . import schedule_plan
    # Saved aliases must inherit the same personal date before dates are calculated,
    # not just be merged afterwards. Keep the saved spelling for replacement chains.
    # Alias views have no Telegram ID: ID lookup must still find one canonical person.
    by_key = {person["key"]: person for person in people}
    people = [*people, *(
        {**by_key[key], "key": alias, "name": alias, "telegram_id": None}
        for alias, key in keys.items() if alias not in by_key and key in by_key
    )]
    assignments = {}
    sources = [None] if draft else sorted(plan.get("approved") or {})
    for source in sources:
        effective = schedule_plan._effective_plan_assignments(
            registry, plan, people, draft=draft, keyed=True, source_sunday=source,
        )
        for day, tasks in effective.items():
            target = assignments.setdefault(day, {})
            for task, assigned in tasks.items():
                target.setdefault(task, []).extend(assigned)
    return {day: {task: [keys.get(person, person) for person in assigned]
                  for task, assigned in tasks.items()} for day, tasks in assignments.items()}


def _after_replacements(before, replacements, people, keys):
    from . import schedule_plan

    after = before.copy()
    remaining = []
    for replacement in replacements:
        day = replacement["event_date"]
        current = after.get(day, {})
        old_key = replacement.get("old_key") or keys.get(
            replacement["old_name"], replacement["old_name"],
        )
        if old_key not in current.get(replacement["task"], ()):
            remaining.append(replacement)
            continue
        after[day] = schedule_plan._apply_assignment_replacements(
            current, [{**replacement, "old_name": old_key}], people, keyed=True,
        )
    return after, remaining


def _conflicts(registry, plan, *, replacements=None):
    service_id, month = plan["service_id"], plan["month"]
    from .assignment_fields import AssignmentFieldResolutionError

    links = [link for link in registry.list_member_together(service_id)
             if link["peer_service_id"] != service_id]
    if not links:
        return []
    people = registry.readiness_people(service_id)
    keys = _member_keys(registry, service_id, people)
    comparable = plan.get("approved") is not None
    try:
        before = _assignments(registry, plan, people, keys) if comparable else {}
    except AssignmentFieldResolutionError:
        if replacements is not None:
            raise
        # A new plan supersedes ambiguous old replacements. Check every
        # link against the peer schedule, even if the new plan removes it.
        comparable = False
        before = {}
    if replacements is None:
        after = _assignments(registry, plan, people, keys, draft=True)
        remaining = []
    else:
        after, remaining = _after_replacements(before, replacements, people, keys)
        if after == before:
            return []
    labels = {service["id"]: service["name"] for service in registry.list_services()}
    warnings = []
    for link in links:
        peer_service = link["peer_service_id"]
        own_key = keys.get(link["name"])
        own_days = _days(after, own_key)
        before_days = _days(before, own_key)
        # Existing conflicts unaffected by this operation do not need acceptance again.
        if comparable and own_days == before_days:
            continue
        peer_people = registry.readiness_people(peer_service)
        peer_keys = _member_keys(registry, peer_service, peer_people)
        peer_key = peer_keys.get(link["peer_name"])
        peer_months = {}
        for peer_month in sorted(_source_months(month)):
            peer = registry.get_schedule_plan(peer_service, peer_month)
            if peer is None or peer.get("approved") is None:
                continue
            peer_months[peer_month] = _days(_assignments(registry, peer, peer_people, peer_keys), peer_key)
        # Both sides use one actual-date scope: calendar month plus the dates of
        # the target plans (including dates being removed). Adjacent own approvals
        # can retain a common day even when this particular assignment is removed.
        scope = own_days | before_days | peer_months.get(month, set())

        def in_scope(day):
            return day.strftime("%Y-%m") == month or day in scope

        for own_month in sorted(_source_months(month) - {month}):
            adjacent = registry.get_schedule_plan(service_id, own_month)
            if adjacent is not None and adjacent.get("approved") is not None:
                previous = _assignments(registry, adjacent, people, keys)
                # One change can only belong to one source plan. The same
                # date and task in two adjacent approvals can be two seats.
                updated, _ = _after_replacements(previous, remaining, people, keys)
                own_days.update(day for day in _days(updated, own_key) if in_scope(day))
                before_days.update(day for day in _days(previous, own_key) if in_scope(day))
        if comparable and own_days == before_days:
            continue
        peer_days = {day for days in peer_months.values() for day in days if in_scope(day)}
        if month not in peer_months and not peer_days:
            continue
        if own_days == peer_days:
            continue
        warnings.append(
            "⚠️ Нарушится совместное служение «Вместе».\n"
            f"{link['name']} — {labels.get(service_id, service_id)}\n"
            f"После {'замены' if replacements else 'утверждения'}: {_dates(own_days)}\n\n"
            f"{link['peer_name']} — {labels.get(peer_service, peer_service)}\n"
            f"В утверждённом графике: {_dates(peer_days)}\n\n"
            f"Даты не совпадут. График «{labels.get(peer_service, peer_service)}» "
            "автоматически не изменится."
        )
    return warnings


def check_plan(registry, plan):
    """Capture warnings and the revision checked again before publication/save."""
    service_id, month = plan["service_id"], plan["month"]
    revisions = {key: registry.together_approval_revision(service_id, key) for key in sorted(_source_months(month))}
    warnings = _conflicts(registry, plan)
    registry.check_together_revision(service_id, revisions)
    return TogetherApproval(tuple(warnings), revisions)


def check_replacement(registry, service_id, event_date, task, old_name, substitute):
    return check_replacements(registry, service_id, [{
        "event_date": event_date, "task": task, "old_name": old_name, "substitute": substitute,
    }])


def check_replacements(registry, service_id, changes):
    """Compare participants' actual dates only after applying the entire swap."""
    # A task before/after Sunday may belong to a schedule in an adjacent month.
    months = sorted({(change["event_date"] + timedelta(days=offset)).strftime("%Y-%m")
                     for change in changes for offset in (-6, 0, 6)})
    watched = set().union(*(_source_months(month) for month in months))
    revisions = {month: registry.together_approval_revision(service_id, month) for month in sorted(watched)}
    replacements = [{
        "event_date": change["event_date"], "task": change["task"],
        "old_name": change["old_name"], "old_key": change.get("old_key"),
        "new_name": change["substitute"]["name"],
        "telegram_id": change["substitute"].get("telegram_id"),
        "username": change["substitute"].get("username") or "",
    } for change in changes]
    warnings = []
    for month in months:
        plan = registry.get_schedule_plan(service_id, month)
        if plan is not None and plan.get("approved") is not None:
            warnings.extend(_conflicts(registry, plan, replacements=replacements))
    registry.check_together_revision(service_id, revisions)
    return TogetherApproval(tuple(dict.fromkeys(warnings)), revisions)

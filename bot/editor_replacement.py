"""Approved schedule substitutions and exchanges with single-use confirmations."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import replacement_options, schedule_plan, together_approval
from .excel_parser import ServiceAssignment, ServiceEvent
from .replacement import assign_replacement_batch
from .schedule_editor import EditorConflict, require_editor_version
from .service_registry import StaleReplacementRequest, StaleTogetherConfirmation
from .services import normalized_name


def _today(registry):
    context = getattr(registry, "web_context", None)
    tz = getattr(context, "timezone", None) or getattr(registry, "timezone", None) or ZoneInfo("Europe/Moscow")
    return datetime.now(tz).date()


def _workload(registry, db, sid, people, selected, hidden):
    """Count distinct approved days in each candidate slot's actual calendar month."""
    months = {day.replace(day=1) for day in selected}
    sources = {day.strftime("%Y-%m") for first in months
               for day in (first - timedelta(days=1), first, first + timedelta(days=32))}
    days = set()
    for source in sorted(sources):
        plan = registry.get_schedule_plan(sid, source, connection=db)
        if plan and plan["approved"]:
            days.update(event.event_date for event in schedule_plan.plan_events(plan, people)
                        if event.event_date.replace(day=1) in months)
    dates = defaultdict(set)
    for day in sorted(days):
        # Resolve all overlapping Sunday blocks together. Replay replacements
        # before aliases, with distinct keys for external substitutes.
        actual = registry.effective_assignments(
            sid, day.isoformat(), keyed=True, connection=db, replacement_people={},
        )
        for task, keys in actual.items():
            if normalized_name(task) not in hidden:
                for key in keys:
                    dates[day.replace(day=1), key].add(day)
    return dates


def _choices(registry, sid, month):
    today = _today(registry)
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        plan = registry.get_schedule_plan(sid, month, connection=db)
        if not plan or not plan["approved"]:
            return [], [], {}, False
        people = registry.readiness_people(sid, connection=db)
        settings = registry.get_readiness_settings(sid, connection=db)
        hidden = schedule_plan.disabled_schedule_tasks(registry.list_service_tasks(sid, connection=db))
        # The general event loader also creates missing contacts. A preview
        # only reads this service and follows the original Sunday over month boundaries.
        selected, periods = defaultdict(list), {}
        for sunday in plan["approved"]:
            actual = schedule_plan._effective_plan_assignments(
                registry, plan, people, source_sunday=sunday, connection=db,
            )
            anchor = date.fromisoformat(sunday)
            window = schedule_plan._approved_range_window(plan, anchor)
            if window and window[0][0] != window[0][1]:
                start, end = (anchor + timedelta(days=n) for n in window[0])
                roles = schedule_plan.range_assignment_roles(registry, sid, anchor, (*window, actual))
                # Legacy approvals lack a frozen list of personal days.
                default = anchor + timedelta(days=plan["approved_tasks"][0].get("default_day") or 0)
                for (day, name), fixed in roles.items():
                    if day == default and False in fixed:
                        periods[day, window[1], name] = f"{start:%d.%m}–{end:%d.%m}"
            for day, tasks in actual.items():
                for task, names in tasks.items():
                    if normalized_name(task) not in hidden:
                        selected[day].extend((task, name) for name in names if name)
        dates = _workload(registry, db, sid, people, selected, hidden)
        duties = defaultdict(set)
        slots, events = [], []
        for day in sorted(selected):
            iso = day.isoformat()
            assigned = registry.effective_assignments(sid, iso, keyed=True, connection=db)
            displayed = registry.effective_assignments(sid, iso, connection=db)
            items = []
            for (task, name), count in Counter(selected[day]).items():
                if count != 1:
                    continue
                keys = registry.replacement_old_keys(sid, iso, task, name, connection=db, people=people,
                                                     assigned=assigned, displayed=displayed)
                if len(keys) != 1:
                    continue
                if day < today:
                    continue
                duties[keys[0], task].add(iso)
                items.append(ServiceAssignment(task, name))
                slots.append((day, task, name, assigned.get(task, []), displayed.get(task, [])))
            if items:
                events.append(ServiceEvent(sid, day, tuple(items)))
    qualified = Counter((p["name"], task) for p in people for task in p["tasks"])
    # A former Excel assignee stays visible so someone can take their
    # place. Their saved duties do not make them eligible as a substitute.
    candidates = {f"p{i}": person for i, person in enumerate(people) if person["in_roster"]}
    result = []
    for day, task, name, taken, shown in slots:
        choices = []
        for key, person in candidates.items():
            if (task not in person["tasks"] or person["key"] in taken or person["name"] in shown
                    or qualified[person["name"], task] != 1):
                continue
            load = dates[day.replace(day=1), person["key"]]
            limit = person["month_limit"][1] if person["month_limit"] else settings["month_max"]
            choices.append({"key": key, "name": person["name"], "load": len(load),
                            "busy": day in load, "at_limit": limit is not None and len(load) >= limit,
                            "dates": sorted(duties[person["key"], task])})
        choices.sort(key=lambda item: (item["busy"], item["load"], item["name"]))
        slot = {"day": day.isoformat(), "task": task, "name": name}
        # A date disappearing at midnight must not shift another seat into its place.
        result.append({**slot, "key": registry.schedule_plan_version(slot), "candidates": choices,
                       "period": periods.get((day, task, name))})
    return result, events, candidates, bool(plan.get("draft_changed"))


def _prepare(registry, identity, payload):
    _, sid, month, _ = identity
    require_editor_version(registry, *identity)
    slots, events, candidates, draft = _choices(registry, sid, month)
    if payload["action"] == "replacement_options":
        require_editor_version(registry, *identity)
        return slots
    slot = next((s for s in slots if s["key"] == payload["slot"]), None)
    candidate = next((c for c in slot["candidates"] if c["key"] == payload["candidate"]), None) if slot else None
    if not candidate:
        raise EditorConflict
    person = candidates[payload["candidate"]]
    day = date.fromisoformat(slot["day"])
    options = replacement_options.build_options(registry, sid, day, slot["task"], slot["name"], person, events)
    allowed = {(s["day"], s["task"], s["name"]): s["period"] for s in slots}
    result = []
    for option in options:
        changes, error = option["changes"], option["error"]
        if any((c["event_date"].isoformat(), c["task"], c["old_name"]) not in allowed for c in changes):
            continue
        approval = None
        warnings = list(option["warnings"])
        if candidate["busy"]:
            warnings.append("У участника уже есть задача на этот день.")
        elif candidate["at_limit"] and not option["swap_date"]:
            warnings.append("Достигнут лимит дней в месяце.")
        if not error:
            try:
                registry.validate_replacement_batch(sid, changes)
                approval = together_approval.check_replacements(registry, sid, changes)
                warnings.extend(approval.warnings)
            except (StaleReplacementRequest, StaleTogetherConfirmation) as exc:
                raise EditorConflict from exc
            except ValueError as exc:
                error = str(exc)
        if draft:
            warnings.append("В графике есть неутверждённые правки. Черновик останется без изменений.")
        result.append(({
            "swap_date": option["swap_date"].isoformat() if option["swap_date"] else None,
            "outside_team": option["outside_team"], "duty": option["duty"],
            "duty_changed": option["duty_changed"], "warnings": warnings, "error": error,
            "together": bool(approval and approval.warnings),
            "changes": [{"day": c["event_date"].isoformat(), "task": c["task"],
                         "period": allowed[c["event_date"].isoformat(), c["task"], c["old_name"]],
                         "old_name": c["old_name"], "new_name": c["substitute"]["name"]} for c in changes],
        }, changes, approval))
    require_editor_version(registry, *identity)
    return result


def _confirm(registry, identity, changes, approval):
    sid = identity[1]
    require_editor_version(registry, *identity)
    if any(c["event_date"] < _today(registry) for c in changes):
        raise EditorConflict
    if together_approval.check_replacements(registry, sid, changes) != approval:
        raise EditorConflict
    service = registry.get_service(sid)
    require_editor_version(registry, *identity)
    return service


class Replacements:
    def __init__(self):
        self.pending = OrderedDict()

    async def handle(self, registry, bot, actor, sid, month, payload):
        action = payload.get("action")
        fields = {"replacement_options": (), "replacement_preview": ("slot", "candidate"),
                  "replacement_commit": ("token",)}
        if (type(action) is not str or action not in fields or set(payload) != {"action", "version", *fields[action]}
                or not all(type(value) is str for value in payload.values())):
            raise ValueError("Проверьте параметры замены.")
        version = payload["version"]
        identity = actor, sid, month, version
        if action != "replacement_commit":
            result = await asyncio.to_thread(_prepare, registry, identity, payload)
            if action == "replacement_options":
                return {"version": version, "slots": result}
            options = []
            for item, changes, approval in result:
                token = None
                if approval is not None:
                    token = secrets.token_urlsafe(24)
                    self.pending[token] = (identity, time.monotonic() + 300, changes, approval)
                    while len(self.pending) > 256:
                        self.pending.popitem(last=False)
                options.append({**item, "token": token})
            return {"version": version, "options": options}
        token = payload["token"]
        pending = self.pending.get(token)
        if not pending or pending[0] != identity:
            raise EditorConflict
        del self.pending[token]
        _, expires, changes, approval = pending
        if time.monotonic() >= expires:
            raise EditorConflict
        try:
            service = await asyncio.to_thread(_confirm, registry, identity, changes, approval)
            context = registry.web_context
            saved = await assign_replacement_batch(
                bot, registry, service, changes, actor_id=actor, admin_actor_id=context.admin_id,
                logger=logging.getLogger(__name__), report_limit=4096, expected_together=approval.revisions,
                cancel_replacement_close=getattr(context, "cancel_replacement_close", None), require_active=True,
                expected_editor=(month, version),
            )
        except (StaleReplacementRequest, StaleTogetherConfirmation) as exc:
            raise EditorConflict from exc
        if not saved:
            raise EditorConflict
        return {"saved": True}

"""Assembly programme. Display labels are never account identifiers."""
import json
from datetime import date, timedelta

from . import schedule_plan

MAIN = "Дополнительные служения"
SECOND = "Вторая часть"
COMMUNION = "Причастие"
EMPTY = {"нет", "-", "—"}


def kind(label):
    key = " ".join(label.lstrip(" *").lower().split())
    return {"2-я часть": SECOND, "2я часть": SECOND, "причастие": COMMUNION}.get(key)


def from_notes(notes):
    result = {MAIN: [], SECOND: []}
    for label, value in notes:
        tag = kind(label)
        value = (value or "").strip()
        if value.lower() in EMPTY:
            continue
        if tag == SECOND:
            result[SECOND].extend([name.strip(), ""] for name in value.split(",") if name.strip())
        elif tag == COMMUNION:
            result[MAIN].append([COMMUNION, value])
    return result


def entries(raw, section, tasks):
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("Можно добавить до 20 мероприятий.")
    result = []
    seen = {name.casefold() for name in tasks}
    for pair in raw:
        if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(s, str) for s in pair):
            raise ValueError("Проверьте мероприятие и ответственного.")
        name, person = (" ".join(s.split()) for s in pair)
        if (not name or max(len(name), len(person)) > 100 or name.startswith("*")
                or kind(name) == SECOND or name.casefold() in seen | EMPTY | {SECOND.casefold()}
                or person.casefold() in EMPTY or section == SECOND and (kind(name) or "," in name)):
            raise ValueError("Проверьте название, повторы и ответственного. Причастие относится к основной части.")
        seen.add(name.casefold())
        result.append([COMMUNION if kind(name) else name, person])
    return result


def read(registry, db, plan, draft):
    source = getattr(registry, "schedule_source_key", None)
    notes = schedule_plan._saved_schedule_notes(registry, "assembly", connection=db)
    saved = json.loads(plan.get("programme_json") or "{}")
    approved = saved.get("days", {}) if saved.get("source") == source else {}
    changes = json.loads(plan.get("programme_draft_json") or "{}") if draft else {}
    return {day: changes.get(day, approved.get(day, from_notes(notes.get(day, [])))) for day in plan["dates"]}


def catalogue(db, days):
    options = {MAIN: [COMMUNION], SECOND: ["Членское собрание", "Молитвенное собрание"]}
    names = []

    def collect(programme):
        for parts in programme.values():
            for section, items in parts.items():
                for label, person in items:
                    if label not in options[section]:
                        options[section].append(label)
                    if person and person not in names:
                        names.append(person)

    collect(days)
    for saved, draft in db.execute(
        "SELECT programme_json,programme_draft_json FROM schedule_plans WHERE service_id='assembly' "
        "ORDER BY month DESC LIMIT 24"
    ):
        collect(json.loads(saved or "{}").get("days", {}))
        collect(json.loads(draft or "{}"))
    return options, names


def programme_notes(notes, days, old_days, *, display=False):
    for day, parts in days.items():
        labels = {name for name, _ in old_days.get(day, {}).get(MAIN, []) + parts[MAIN]}
        rows = [(k, v) for k, v in notes.get(day, ()) if not kind(k) and k not in labels]
        rows.extend(parts[MAIN])
        if display:
            if parts[SECOND]:
                rows.append((SECOND, ""))
                rows.extend(parts[SECOND])
        else:
            rows.append(("2я часть", ", ".join(name for name, _ in parts[SECOND]) or "нет"))
        notes[day] = rows


def publish(registry, db, plan):
    if plan["service_id"] != "assembly":
        return
    source = getattr(registry, "schedule_source_key", None)
    if not source:
        if plan.get("programme_draft_json"):
            raise ValueError("Не настроен источник графика для афиши.")
        return
    days = read(registry, db, plan, True)
    month = plan["month"]
    notes = schedule_plan._saved_schedule_notes(registry, "assembly", connection=db)
    old = json.loads(plan.get("programme_json") or "{}")
    programme_notes(notes, days, old.get("days", {}) if old.get("source") == source else {})
    registry._import_assembly_notes(db, month, notes)
    db.execute("UPDATE schedule_plans SET programme_json=?, programme_draft_json=NULL "
               "WHERE service_id='assembly' AND month=?",
               (json.dumps({"source": source, "days": days}, ensure_ascii=False), month))


def protect(db, source, before, incoming):
    """Only explicit Excel imports can replace approved programme dates."""
    dates = set()
    for (raw,) in db.execute("SELECT programme_json FROM schedule_plans WHERE service_id='assembly' "
                             "AND programme_json IS NOT NULL"):
        saved = json.loads(raw)
        if saved["source"] == source:
            dates.update(saved["days"])

    def protected(row):
        return row[0] == "assembly" and row[1] in dates

    return [r for r in incoming if not protected(r)] + [r for r in before if protected(r)]


def has_issue_ids(db):
    return db.projected and any(r[1] == "issue_id" for r in db.execute("PRAGMA table_info(service_tasks)"))


def permissions(db):
    """Only verified, active memberships and current issue IDs grant access."""
    if not has_issue_ids(db):
        return {}
    scopes = {str(key): name for key, name in db.execute(
        "SELECT issue_id,name FROM service_tasks WHERE service_id='assembly' AND enabled=1"
    ) if key is not None}
    scopes.update({MAIN: MAIN, SECOND: SECOND})
    result = {}
    for member, external, raw in db.execute(
        "SELECT DISTINCT m.membership_id,a.external_id,e.scopes_json FROM memberships m "
        "JOIN identity_sources x USING(service_id,membership_id,user_id) "
        "JOIN user_accounts a ON x.account_id=a.account_id AND m.user_id=a.user_id "
        "LEFT JOIN assembly_editors e USING(membership_id) "
        "WHERE m.service_id='assembly' AND m.state='active' AND x.retired_at IS NULL "
        "AND x.source_table IN ('service_members','responsible_contacts') "
        "AND a.provider='telegram' AND a.valid_to IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM identity_review r WHERE r.source_id=x.source_id AND r.resolved_at IS NULL)"
    ):
        result[member] = (int(external), [scopes[k] for k in json.loads(raw or "[]") if k in scopes])
    return result


def allowed(db, actor):
    if not db.execute("SELECT 1 FROM services WHERE id='assembly' AND enabled=1 AND archived=0").fetchone():
        return []
    return [scope for uid, roles in permissions(db).values() if uid == actor for scope in roles]


def grant(db, actor, registry, payload):
    member = payload.get("member")
    scopes = payload.get("scopes")
    keys = {row["name"]: row["key"] for row in registry.list_service_tasks(
        "assembly", connection=db, include_ids=True) if row["enabled"]}
    keys.update({MAIN: MAIN, SECOND: SECOND})
    if (type(member) is not int or member not in permissions(db) or not isinstance(scopes, list)
            or len(scopes) > len(keys) or any(not isinstance(s, str) or s not in keys for s in scopes)):
        raise ValueError("Проверьте участника и задачи.")
    db.execute("INSERT INTO assembly_editors VALUES (?,?) ON CONFLICT(membership_id) "
               "DO UPDATE SET scopes_json=excluded.scopes_json", (member, json.dumps([keys[s] for s in scopes])))
    registry._audit(db, actor, "assembly_access", "assembly", {"member": member, "scopes": scopes})


def person_labels(people):
    """Use exactly the editor's numbered labels for the current roster snapshot."""
    counts = {}
    labels = {}
    for person in people:
        name, key = person["name"], person["key"]
        counts[name] = counts.get(name, 0) + 1
        labels[key] = name if key == name else f"{name} · №{counts[name]}"
    return labels


def suggest(registry, plan, run, programme, target, redo, active=None):
    from dataclasses import replace
    from . import readiness, schedule_planner

    if any(t.get("requires_any") for t in plan["tasks"]):
        raise ValueError("Для связанных задач используйте полный пересчёт графика.")
    if active is None:
        active = {t["name"]: t["name"] for t in plan["tasks"]}
    labels = {current: label for label, current in active.items()}
    if len(labels) != len(active):
        raise ValueError("Проверьте повторяющиеся задачи графика.")
    frozen = [dict(t, name=active[t["name"]]) for t in plan["tasks"] if t["name"] in active]
    summary = readiness.summarize(
        registry, {**schedule_plan.plan_run(plan, run), "dates": plan["dates"]}, assume_free=plan["run_id"] is None,
        frozen_tasks=frozen, with_together=False,
        last_served={k: date.fromisoformat(v) for k, v in plan["last_served"].items() if v},
    )
    data = summary.plan_input
    if not data:
        raise ValueError("Нет участников для расчёта.")
    # Reserve existing assignments before invoking the same monthly planner.
    retained = {}
    blocked = {k: set(v) for k, v in data.unavailable.items()}
    skip = set(data.skipped)
    changes = []
    fixed = {}
    roster = {p["key"]: p for p in summary.people}
    display = person_labels(summary.people)
    actual = dict(data.slot_dates)
    if redo:
        # Apply the editor's exact pruning rules to a private copy before matching.
        from copy import deepcopy
        from .schedule_editor import _set_slots
        plan = dict(plan, slots=deepcopy(plan["slots"]), days=deepcopy(plan.get("days", {})))
        for week in data.dates:
            day = week.isoformat()
            removed = {}
            for role in data.needed:
                label = labels.get(role)
                if label is None or target not in (None, label) or (week, role) in skip:
                    continue
                current = plan["slots"].get(day, {}).get(label, [])
                if current:
                    changes.extend(dict(op="remove", day=day, task=label, person=p) for p in current)
                    removed[label] = []
            if removed:
                _set_slots(plan, day, removed)
    for week in data.dates:
        day = week.isoformat()
        for role in data.needed:
            key = week, role
            label = labels.get(role)
            if label is None:
                skip.add(key)
                continue
            # A personal date survives adding a second assignment on that week.
            overrides = plan.get("days", {}).get(day, {})
            for person in data.free:
                if person in overrides or schedule_plan.task_day_key(person, label) in overrides:
                    member = roster.get(person, {"key": person})
                    offset = schedule_plan.slot_offset(plan, member, day, label)
                    if offset is not None:
                        actual[week, role, person] = week + timedelta(days=offset)
            current = plan["slots"].get(day, {}).get(label, [])
            if target not in (None, label) or len(current) >= data.needed[role]:
                skip.add(key)
            elif current and key not in skip:
                fixed[key] = frozenset(current)
        for label, people in plan["slots"].get(day, {}).items():
            role = active.get(label, label)
            for person in people:
                member = roster.get(person, {"key": person})
                offset = schedule_plan.slot_offset(plan, member, day, label)
                slot = week, role, person
                occupied = actual.get(slot, week) if offset is None else week + timedelta(days=offset)
                actual[slot] = occupied
                retained.setdefault(person, set()).add((week, role))
                blocked.setdefault(person, set()).add(occupied)
        names = {name for items in programme.get(day, {}).values() for _, name in items if name}
        for key, name in display.items():
            if name in names:
                retained.setdefault(key, set()).add((week, None))
                blocked.setdefault(key, set()).add(week)
    data = replace(data, slot_dates=actual, skipped=frozenset(skip), extra={},
                   retained={k: frozenset(v) for k, v in retained.items()},
                   unavailable={k: frozenset(v) for k, v in blocked.items()})
    proposed = schedule_planner.build_plan(data)
    if fixed:
        # Keep the planner's preferred matches, then reroute overflow into other vacancies.
        for key, occupants in fixed.items():
            room = data.needed[key[1]] - len(occupants)
            proposed.slots[key] = sorted(occupants) + proposed.slots[key][:room]
        schedule_planner.repair_gaps(proposed, data, fixed=fixed)
    for (week, role), people in proposed.slots.items():
        day = week.isoformat()
        if (week, role) in skip:
            continue
        changes.extend(dict(op="add", day=day, task=labels[role], new_person=p)
                       for p in people if p not in fixed.get((week, role), ()))
    return changes

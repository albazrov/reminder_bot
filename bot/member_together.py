"""Согласование пары в прогнозах. Не меняет голоса и сохранённые графики."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from itertools import chain, combinations, product

from .schedule_planner import (
    Plan, PlanInput, _can_serve, build_plan, fill_preferred_duties, repair_gaps,
)


def assigned_days(plan: Plan, person: str) -> frozenset:
    return frozenset(plan.slot_dates.get((*slot, person), slot[0])
                     for slot, people in plan.slots.items() if person in people)


def positions(data: PlanInput, person: str) -> dict:
    result = {}
    if data.limits.get(person, (0, None))[1] == 0:
        return result
    for week in data.dates:
        for task in sorted(data.tasks.get(person, ())):
            if task not in data.needed or week not in data.free.get(person, ()):
                continue
            actual = data.slot_dates.get((week, task, person), week)
            window = data.slot_windows.get((week, task, person))
            if window is None:
                if not _can_serve(data, person, week, task):
                    continue
                window = (actual, actual)
            else:
                available = data.availability.get(person)
                if available is not None and actual not in available and (actual, task) not in available:
                    continue
            for i in range((window[1] - window[0]).days + 1):
                chosen = window[0] + timedelta(days=i)
                if chosen in data.unavailable.get(person, ()) or (chosen, task) in data.unavailable.get(person, ()):
                    continue
                result.setdefault(chosen, []).append((week, task))
    return result


def _valid(plan: Plan, data: PlanInput) -> bool:
    used = {}
    for slot, people in plan.slots.items():
        if len(people) != len(set(people)) or len(people) > data.needed[slot[1]] + data.extra.get(slot[1], 0):
            return False
        for person in people:
            if not _can_serve(data, person, *slot):
                return False
            actual = data.slot_dates.get((*slot, person), slot[0])
            tasks = used.setdefault((person, actual), [])
            tasks.append(slot[1])
            primary_tasks = set(tasks) - set(data.dependencies)
            if len(tasks) != len(set(tasks)) or (
                len(primary_tasks) > 1
                and not primary_tasks <= data.bundles.get(person, frozenset())
            ):
                return False
        if slot[1] in data.dependencies:
            allowed = {person for task in data.dependencies[slot[1]]
                       for person in plan.slots.get((slot[0], task), ())
                       if data.slot_dates.get((*slot, person), slot[0]) ==
                       data.slot_dates.get((slot[0], task, person), slot[0])}
            for person in set(people) - allowed:
                if data.dependency_modes.get(slot[1]) != "preferred":
                    return False
                day = data.slot_dates.get((*slot, person), slot[0])
                if any(other != slot and person in names
                       and data.slot_dates.get((*other, person), other[0]) == day
                       for other, names in plan.slots.items()):
                    return False
    return True


def _preserves_monthly_limits(plan: Plan, baseline: Plan, data: PlanInput) -> bool:
    loads = plan.load()
    previous_loads = baseline.load()
    # The independent plan already demonstrates the required coverage attainable
    # without any new excess. Preserve only its unavoidable required overflow.
    if any(load > max(high, previous_loads.get(person, 0))
           for person, load in loads.items()
           if (high := data.limits.get(person, (0, None))[1]) is not None):
        return False
    overloaded = {person for person, load in loads.items()
                  if (high := data.limits.get(person, (0, None))[1]) is not None and load > high}
    required_days = {
        (person, plan.slot_dates.get((*slot, person), slot[0]))
        for slot, people in plan.slots.items() if len(people) <= data.needed[slot[1]]
        for person in people
    }
    for slot, people in plan.slots.items():
        # Overloaded people without another required task on this actual day
        # must fit required seats; optional duties on an already-required day
        # do not add monthly load.
        must_be_required = {person for person in people if person in overloaded
                            and (person, plan.slot_dates.get((*slot, person), slot[0])) not in required_days}
        if len(must_be_required) > data.needed[slot[1]]:
            return False
    return True


def _reserved_plan(data: PlanInput, baseline: Plan, reservations: dict, *, require_coverage=True,
                   _anchors=None) -> Plan | None:
    """Зафиксировать пару и восстановить остальные обязательные места потоком."""
    fixed = {slot: set(people) for slot, people in (_anchors or {}).items()}
    reservation_slots = {person: set(chosen) for person, chosen in reservations.items()}
    for person, chosen in reservations.items():
        for slot in chosen:
            fixed.setdefault(slot, set()).add(person)
    availability = dict(data.availability)
    free = dict(data.free)
    for person, chosen in reservations.items():
        allowed = {(data.slot_dates.get((*slot, person), slot[0]), slot[1]) for slot in chosen}
        for week, task in chosen:
            actual = data.slot_dates.get((week, task, person), week)
            bundle = data.bundles.get(person, frozenset())
            if task in bundle:
                for companion in bundle:
                    slot = (week, companion)
                    if (companion in data.needed and _can_serve(data, person, *slot)
                            and data.slot_dates.get((*slot, person), week) == actual):
                        allowed.add((actual, companion))
                        reservation_slots[person].add(slot)
                        if (person in baseline.slots.get(slot, ())
                                and (person in fixed.get(slot, ())
                                     or len(fixed.get(slot, ())) < data.needed[companion] + data.extra.get(companion, 0))):
                            fixed.setdefault(slot, set()).add(person)
            for duty, anchors in data.dependencies.items():
                if (task in anchors and _can_serve(data, person, week, duty)
                        and data.slot_dates.get((week, duty, person), week) == actual):
                    allowed.add((actual, duty))
        availability[person] = frozenset(allowed)
        free[person] = frozenset(slot[0] for slot in chosen)
        for slot in chosen:
            fixed.setdefault(slot, set()).add(person)
    constrained = replace(data, availability=availability, free=free)
    needed = dict(data.needed)
    for slot, people in fixed.items():
        if len(people) > needed[slot[1]] + data.extra.get(slot[1], 0):
            return None
        needed[slot[1]] = max(needed[slot[1]], len(people))
    # repair_gaps работает с обязательными местами; необязательное место
    # пары на время расчёта становится обязательным, оставаясь в max задачи.
    flow_data = replace(constrained, needed=needed)
    plan = Plan({slot: sorted(fixed.get(slot, ())) for slot in baseline.slots},
                needed=needed, slot_dates=data.slot_dates)
    # Сохраняем исходное распределение, пока оно не конфликтует с резервом
    # пары. Поток переставляет только цепочки, нужные для восстановления мест.
    # A directly reserved preferred duty consumes the person's day too.
    # A compatible fixed anchor is already present in the plan.
    busy = {(person, data.slot_dates.get((*slot, person), slot[0]))
            for slot, people in plan.slots.items() for person in people
            if slot[1] not in data.dependencies or data.dependency_modes.get(slot[1]) == "preferred"}
    for slot, people in baseline.slots.items():
        if slot[1] in data.dependencies:
            continue
        for person in people:
            actual = data.slot_dates.get((*slot, person), slot[0])
            if (person in plan.slots[slot] or len(plan.slots[slot]) >= needed[slot[1]]
                    or (person, actual) in busy or not _can_serve(constrained, person, *slot)):
                continue
            if person in reservations and slot not in reservation_slots[person]:
                continue
            plan.slots[slot].append(person)
            busy.add((person, actual))
    repair_gaps(plan, flow_data, fixed={slot: frozenset(people) for slot, people in fixed.items()})
    # Повышенный минимум нужен лишь резерву конкретной даты, а не всему месяцу.
    for slot, people in plan.slots.items():
        limit = max(data.needed[slot[1]], len(fixed.get(slot, ())), len(baseline.slots[slot]))
        if len(people) > limit:
            keep = sorted(people, key=lambda p: (
                p not in fixed.get(slot, ()), p not in baseline.slots[slot], p,
            ))[:limit]
            plan.slots[slot] = [p for p in people if p in keep]
    plan.needed = data.needed
    # Возвращаем прежние необязательные места, когда это по-прежнему допустимо.
    for slot, people in baseline.slots.items():
        if slot[1] in data.dependencies:
            continue
        duty_anchors = {person for duty, anchors in data.dependencies.items() if slot[1] in anchors
                        for person in baseline.slots.get((slot[0], duty), ())}
        # Preserve the duty holder before filling the remaining optional seat.
        for person in sorted(people, key=lambda value: value not in duty_anchors):
            if person in plan.slots[slot] or len(plan.slots[slot]) >= data.needed[slot[1]] + data.extra.get(slot[1], 0):
                continue
            if person in reservations and slot not in reservation_slots[person]:
                continue
            high = data.limits.get(person, (0, None))[1]
            if high is not None and plan.load().get(person, 0) >= high:
                continue
            plan.slots[slot].append(person)
            if not _valid(plan, constrained):
                plan.slots[slot].remove(person)
    # A duty's eligible anchor may occupy an optional primary seat. Restore
    # those seats before choosing duties; otherwise a feasible pair is rejected.
    for duty, anchors in data.dependencies.items():
        for week in data.dates:
            slot = (week, duty)
            if fixed.get(slot) and data.dependency_modes.get(duty) == "preferred":
                continue
            candidates = {person for task in anchors for person in plan.slots.get((week, task), ())
                          if _can_serve(constrained, person, week, duty)
                          and data.slot_dates.get((week, duty, person), week) ==
                          data.slot_dates.get((week, task, person), week)}
            preferred = baseline.slots.get(slot, [])
            plan.slots[slot] = sorted(candidates, key=lambda p: (
                p not in preferred, data.last_duty.get(p, data.dates[0]), p,
            ))[:data.needed[duty]]
    fill_preferred_duties(plan, constrained)
    if _anchors is None and plan.covered_required() < baseline.covered_required():
        # A pair may displace the only duty-qualified person while every primary
        # seat remains full. Ordinary gap repair cannot see that lost duty.
        # Try an eligible anchor first. For a preferred link we can also
        # reserve the duty itself and let the flow refill the other role.
        missing = []
        for duty, anchors in sorted(data.dependencies.items()):
            for week in data.dates:
                if len(plan.slots.get((week, duty), ())) >= data.needed[duty]:
                    continue
                choices = []
                fallback = []
                for person in sorted(data.tasks):
                    if not _can_serve(constrained, person, week, duty):
                        continue
                    if (data.dependency_modes.get(duty) == "preferred"
                            and data.slot_dates.get((week, duty, person), week) == week
                            and person not in reservations):
                        fallback.append(((week, duty), person))
                    for anchor in sorted(anchors):
                        slot = (week, anchor)
                        if (not _can_serve(constrained, person, *slot)
                                or data.slot_dates.get((*slot, person), week) !=
                                data.slot_dates.get((week, duty, person), week)):
                            continue
                        if person in reservations and slot not in reservation_slots[person]:
                            continue
                        choices.append((slot, person))
                if choices or fallback:
                    missing.append(choices + fallback)
        for trial, choices in enumerate(product(*missing) if missing else ()):
            if trial >= 128:
                break
            anchor_fixed = {}
            for slot, person in choices:
                anchor_fixed.setdefault(slot, set()).add(person)
            if any(len(people | fixed.get(slot, set())) >
                   data.needed[slot[1]] + data.extra.get(slot[1], 0)
                   for slot, people in anchor_fixed.items()):
                continue
            repaired = _reserved_plan(data, baseline, reservations,
                                      require_coverage=True, _anchors=anchor_fixed)
            if repaired is not None:
                return repaired
    if ((require_coverage and plan.covered_required() < baseline.covered_required())
            or not _valid(plan, constrained)
            or not _preserves_monthly_limits(plan, baseline, data)):
        return None
    if any(assigned_days(plan, p) != frozenset(data.slot_dates.get((*slot, p), slot[0]) for slot in chosen)
           for p, chosen in reservations.items()):
        return None
    plan.together_slots = frozenset((*slot, person)
                                     for person, chosen in reservations.items() for slot in chosen)
    return plan


def coordinate(plans: dict[str, Plan], inputs: dict[str, PlanInput], pairs: list,
               *, answer_times: dict | None = None, frozen: dict | None = None,
               preferred_days: dict | None = None) -> tuple[dict, list]:
    """Совместный поиск по всем парам с пересмотром предыдущих резервов.

    Сначала проверяются ограниченные пары и предпочтения последнего ответа.
    При несовместимости ищется максимальное число подтверждённых пар.
    Бюджет ограничивает тяжёлые комбинации; неподтверждение не объявляется
    доказательством невозможности. Исходное покрытие не уменьшается.
    """
    answer_times, frozen = answer_times or {}, frozen or {}
    initial = {**plans, **frozen}
    candidates, failures = [], []
    for left, right in sorted(set(tuple(sorted(pair)) for pair in pairs)):
        endpoints = (left, right)
        possible = {e: ({day: [] for day in assigned_days(frozen[e[0]], e[1])}
                        if e[0] in frozen else positions(inputs[e[0]], e[1]))
                    for e in endpoints}
        common = set(possible[left]) & set(possible[right])
        fixed_days = [assigned_days(frozen[service], person)
                      for service, person in endpoints if service in frozen]
        if fixed_days:
            common &= set(fixed_days[0])
        if not common or any(days != fixed_days[0] for days in fixed_days):
            reason = ("выбраны разные допустимые даты" if not common
                      and all(e in answer_times for e in endpoints)
                      and all(possible[e] for e in endpoints)
                      else "нет общей допустимой даты")
            failures.append((left, right, reason))
            continue
        anchor = max(endpoints, key=lambda e: (answer_times.get(e, ""), e))
        desired = (preferred_days.get(anchor, frozenset()) if preferred_days is not None
                   else assigned_days(initial[anchor[0]], anchor[1])) & common
        candidates.append((endpoints, possible, common, fixed_days, desired))
    candidates.sort(key=lambda c: (len(c[2]), c[0]))
    best, best_chosen = initial, frozenset()
    attempts = 0
    budget = 10000

    def valid_state(current, chosen):
        return all(current[service].covered_required() >= baseline.covered_required()
                   for service, baseline in plans.items() if service not in frozen) and all(
            assigned_days(current[left[0]], left[1]) and
            assigned_days(current[left[0]], left[1]) == assigned_days(current[right[0]], right[1])
            for left, right in chosen
        )

    def trials(candidate, reservations, working_inputs):
        nonlocal attempts
        endpoints, possible, common, fixed_days, desired = candidate
        counts = sorted(range(1, len(common) + 1), key=lambda n: (abs(n - max(1, len(desired))), n))
        targets = ([frozenset(fixed_days[0])] if fixed_days else chain(
            [frozenset(desired)] if desired else [],
            (frozenset(group) for n in counts for group in combinations(sorted(common), n)),
        ))
        seen_targets = set()
        for target in targets:
            if attempts >= budget:
                return
            if not target or target in seen_targets or not target <= common:
                continue
            seen_targets.add(target)
            choices = [(endpoint, day, possible[endpoint][day])
                       for endpoint in endpoints if endpoint[0] not in frozen for day in sorted(target)]
            for selected in product(*(slots for _, _, slots in choices)):
                if attempts >= budget:
                    return
                attempts += 1
                trial_reservations = {service: dict(values) for service, values in reservations.items()}
                trial_inputs = dict(working_inputs)
                for service, person in endpoints:
                    if service not in frozen:
                        trial_reservations[service][person] = []
                for ((service, person), actual, _), slot in zip(choices, selected):
                    trial_reservations[service][person].append(slot)
                    data = trial_inputs[service]
                    dates = {**data.slot_dates, (*slot, person): actual}
                    availability = dict(data.availability)
                    if person in availability:
                        availability[person] = availability[person] | {(actual, slot[1])}
                    trial_inputs[service] = replace(data, slot_dates=dates, availability=availability)
                trial_plans = {}
                for service in sorted({e[0] for e in endpoints}):
                    proposed = frozen.get(service)
                    if proposed is None:
                        proposed = _reserved_plan(trial_inputs[service], plans[service],
                                                  trial_reservations[service], require_coverage=False)
                    if proposed is None:
                        break
                    trial_plans[service] = proposed
                else:
                    if all(assigned_days(trial_plans[service], person) == target for service, person in endpoints):
                        yield trial_plans, trial_reservations, trial_inputs

    def search(index, current, reservations, working_inputs, chosen):
        nonlocal best, best_chosen
        if len(chosen) > len(best_chosen) and valid_state(current, chosen):
            best, best_chosen = current, chosen
        if (index == len(candidates) or len(best_chosen) == len(candidates)
                or len(chosen) + len(candidates) - index <= len(best_chosen) or attempts >= budget):
            return
        candidate = candidates[index]
        for proposed, new_reservations, new_inputs in trials(candidate, reservations, working_inputs):
            search(index + 1, {**current, **proposed}, new_reservations, new_inputs,
                   chosen | {candidate[0]})
            if len(best_chosen) == len(candidates):
                return
        search(index + 1, current, reservations, working_inputs, chosen)

    search(0, initial, {service: {} for service in inputs}, dict(inputs), frozenset())
    for endpoints, *_ in candidates:
        if endpoints not in best_chosen:
            failures.append((*endpoints, "назначения не удалось согласовать с ограничениями графика"))
    return best, sorted(failures)


def _prior_service_days(registry, service, month, people):
    from datetime import date
    from . import schedule_plan

    year, number = map(int, month.split("-"))
    previous_year, previous_month = schedule_plan.previous_month(year, number)
    previous = registry.get_schedule_plan(service, f"{previous_year:04d}-{previous_month:02d}")
    served = {}
    if previous and previous.get("approved") is not None:
        effective = _pair_assignments(registry, previous, people, draft=False)
        for day, tasks in effective.items():
            for names in tasks.values():
                for person in names:
                    served[person] = max(served.get(person, date.min), day)
    return served


def _pair_assignments(registry, plan, people, *, draft):
    # Approval warnings and planning must apply the same week-specific changes.
    from .together_approval import _assignments, _member_keys

    keys = _member_keys(registry, plan["service_id"], people)
    return _assignments(registry, plan, people, keys, draft=draft)


def _invalid_pair_note(registry, service, link):
    try:
        registry.member_together(service, link["name"])
    except ValueError as exc:
        return (f"ℹ️ Совместное назначение не подтверждено: {link['name']} и "
                f"{link['peer_name']}. {exc}")
    return None


def reconcile(registry, run, primary):
    """Согласовать прогнозы связанных служений одного месяца без записей в БД."""
    from . import readiness, schedule_plan

    method = getattr(registry, "list_member_together", None)
    if method is None or not method(run["service_id"]):
        return
    month = run["month"]
    year, number = map(int, month.split("-"))
    summaries = {run["service_id"]: primary}
    service_rows = registry.list_services()
    enabled = {s["id"] for s in service_rows if s["enabled"]}
    unavailable_notes = []
    invalid = set()
    links, queue = [], [run["service_id"]]
    while queue:
        service = queue.pop(0)
        for link in method(service):
            peer_service = link["peer_service_id"]
            if peer_service not in enabled or service not in enabled:
                if service == run["service_id"]:
                    unavailable_notes.append(
                        f"ℹ️ Совместное назначение не подтверждено: {link['name']} и "
                        f"{link['peer_name']} — связанное служение недоступно."
                    )
                continue
            note = _invalid_pair_note(registry, service, link)
            if note:
                endpoints = frozenset(((service, link["name"]), (peer_service, link["peer_name"])))
                if service == run["service_id"] and endpoints not in invalid:
                    unavailable_notes.append(note)
                    invalid.add(endpoints)
                continue
            links.append(((service, link["name"]), (peer_service, link["peer_name"])))
            if peer_service in summaries:
                continue
            peer_run = registry.get_readiness_run(peer_service, month)
            if not peer_run or peer_run["status"] == "skipped":
                peer_run = schedule_plan.free_run(peer_service, year, number)
            people = registry.readiness_people(peer_service)
            served = _prior_service_days(registry, peer_service, month, people)
            summaries[peer_service] = readiness.summarize(
                registry, peer_run, assume_free=peer_run["id"] is None,
                last_served=served, with_together=False,
            )
            queue.append(peer_service)
    people = {(service, p["name"]): p["key"]
              for service, summary in summaries.items() for p in summary.people}
    for service, summary in summaries.items():
        by_id = {p["telegram_id"]: p["key"] for p in summary.people if p["telegram_id"]}
        for member in registry.list_service_members(service):
            if member["telegram_id"] in by_id:
                people[(service, member["name"])] = by_id[member["telegram_id"]]
    labels = {s["id"]: s["name"] for s in service_rows}
    names = {(service, p["key"]): f"{p['name']} — {labels.get(service, service)}"
             for service, summary in summaries.items() for p in summary.people}
    pairs = [((a[0], people[a]), (b[0], people[b])) for a, b in links if a in people and b in people]
    plans = {s: summary.plan for s, summary in summaries.items()}
    frozen = {}
    for service, summary in summaries.items():
        saved = registry.get_schedule_plan(service, month)
        if service != run["service_id"] and saved and (saved.get("approved") is not None or saved.get("edited")):
            effective = _pair_assignments(
                registry, saved, summary.people, draft=saved.get("approved") is None,
            )
            frozen[service] = Plan({(day, task): list(assigned)
                                    for day, tasks in effective.items() for task, assigned in tasks.items()},
                                   summary.plan_input.needed)
    # Приоритет даты пары должен быть одинаков при любом порядке построения
    # служений: используем общую сохранённую историю, а не случайный порядок
    # загрузки истории Excel для текущего открытого экрана.
    preferred_days = {}
    for service, summary in summaries.items():
        preference = build_plan(replace(
            summary.plan_input,
            last_served=_prior_service_days(registry, service, month, summary.people),
        ))
        preferred_days.update({(service, p["key"]): assigned_days(preference, p["key"])
                               for p in summary.people})
    result, failures = coordinate(plans, {s: v.plan_input for s, v in summaries.items()}, pairs,
                                  preferred_days=preferred_days,
                                  answer_times={(s, p): t for s, v in summaries.items() for p, t in v.answer_times.items()},
                                  frozen=frozen)
    if primary.together_revision != registry.together_revision(run["service_id"], month):
        from .service_registry import StaleDraftRefresh
        raise StaleDraftRefresh("Ответы или настройки пары изменились во время расчёта.")
    primary.plan = result[run["service_id"]]
    primary.together_notes_checked = True
    primary.together_notes = unavailable_notes + [
        f"ℹ️ Совместное назначение не подтверждено: {names[left]} и {names[right]} — {reason}."
        for left, right, reason in failures if run["service_id"] in (left[0], right[0])
    ]


def saved_pair_notes(registry, plan, summary, *, draft: bool):
    """Проверка уже сохранённого черновика, ручных изменений и замен."""
    links = registry.list_member_together(plan["service_id"])
    if not links:
        return []
    effective = _pair_assignments(
        registry, plan, summary.people, draft=draft,
    )
    own = {}
    for day, tasks in effective.items():
        for assigned in tasks.values():
            for person in assigned:
                own.setdefault(person, set()).add(day)
    by_name = {p["name"]: p["key"] for p in summary.people}
    by_id = {p["telegram_id"]: p["key"] for p in summary.people if p["telegram_id"]}
    for member in registry.list_service_members(plan["service_id"]):
        if member["telegram_id"] in by_id:
            by_name[member["name"]] = by_id[member["telegram_id"]]
    labels = {s["id"]: s["name"] for s in registry.list_services()}
    notes, seen = [], set()
    for link in links:
        left = (plan["service_id"], link["name"])
        right = (link["peer_service_id"], link["peer_name"])
        pair = tuple(sorted((left, right)))
        if pair in seen or left[1] not in by_name:
            continue
        seen.add(pair)
        note = _invalid_pair_note(registry, left[0], link)
        if note:
            notes.append(note)
            continue
        own_days = own.get(by_name[left[1]], set())
        if right[0] == left[0]:
            peer_days = own.get(by_name.get(right[1]), set())
            missing = False
        else:
            peer = registry.get_schedule_plan(right[0], plan["month"])
            missing = peer is None
            peer_days = set()
            if peer:
                people = registry.readiness_people(right[0])
                member = next((m for m in registry.list_service_members(right[0]) if m["name"] == right[1]), None)
                person = next((p for p in people if p["name"] == right[1] or (
                    member and member["telegram_id"] and p["telegram_id"] == member["telegram_id"]
                )), None)
                if person:
                    effective = _pair_assignments(
                        registry, peer, people, draft=peer.get("approved") is None,
                    )
                    peer_days = {day for day, tasks in effective.items()
                                 if any(person["key"] in assigned for assigned in tasks.values())}
        if not own_days or own_days != peer_days:
            reason = ("график второго служения ещё не сформирован" if missing else
                      "допустимые даты или назначения не совпадают")
            notes.append(f"ℹ️ Совместное назначение не подтверждено: {left[1]} — {labels.get(left[0], left[0])} "
                         f"и {right[1]} — {labels.get(right[0], right[0])}; {reason}.")
    return notes

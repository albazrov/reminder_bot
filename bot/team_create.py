"""Insert a new local roster entry or add an existing verified membership."""
from __future__ import annotations

import json
import re
import sys
from functools import cache

from .identity_catalog import backfill_catalog
from .service_registry import SHORT_NAME_LIMIT
from .services import normalized_name, split_day_key
from .team_binding import binding_info
from .team_changes import StaleCard, _digest, _target
from .team_directory import _tasks
from .team_links import can_add, editable_services, pair_members, roster_entry, snapshot_keys


class NameConflict(StaleCard):
    """The proposed label would reuse another person's current or historical key."""


_SUFFIX = re.compile(r" · (?:\d+|без Telegram)$", re.IGNORECASE)


def _label(value, limit, *, required):
    if type(value) is not str or not value.isprintable():
        raise ValueError
    value = " ".join(value.split())
    if (required and not value) or len(value) > limit or value.startswith("@") or _SUFFIX.search(value):
        raise ValueError
    return value


def _reserved(db, service):
    # The legacy task writer also removes days and slots by name. Check all months,
    # including approved guests, before allowing it to insert a previously unseen key.
    labels = {normalized_name(row[0]) for row in db.execute(
        "SELECT name FROM service_members WHERE service_id=:sid "
        "UNION ALL SELECT name FROM responsible_contacts WHERE service_id=:sid "
        "UNION ALL SELECT name FROM username_bindings WHERE service_id=:sid "
        "UNION ALL SELECT local_name FROM memberships WHERE service_id=:sid "
        "UNION ALL SELECT name FROM service_member_exclusions WHERE service_id=:sid "
        "UNION ALL SELECT name FROM service_display_names WHERE service_id=:sid "
        "UNION ALL SELECT short_name FROM service_display_names WHERE service_id=:sid "
        "UNION ALL SELECT name FROM member_together WHERE service_id=:sid "
        "UNION ALL SELECT peer_name FROM member_together WHERE peer_service_id=:sid "
        "UNION ALL SELECT old_name FROM service_replacements WHERE service_id=:sid "
        "UNION ALL SELECT new_name FROM service_replacements WHERE service_id=:sid "
        "UNION ALL SELECT old_name FROM service_replacement_history WHERE service_id=:sid "
        "UNION ALL SELECT new_name FROM service_replacement_history WHERE service_id=:sid", {"sid": service},
    )}
    for slots, approved, days in db.execute(
        "SELECT slots_json,approved_json,days_json FROM schedule_plans WHERE service_id=?", (service,),
    ):
        for raw in (slots,) if approved is None else (slots, approved):
            keys = snapshot_keys(raw)
            if keys is None:
                raise StaleCard
            labels.update(normalized_name(_SUFFIX.sub("", key)) for key in keys)
        try:
            for day in json.loads(days or "{}").values():
                labels.update(normalized_name(_SUFFIX.sub("", split_day_key(key)[0])) for key in day.keys())
        except (ValueError, TypeError, AttributeError, RecursionError):
            raise StaleCard from None
    return labels


def _options(registry, db, actor, service):
    services = editable_services(registry, db, actor)
    if service not in services or not services[service][1]:
        raise PermissionError
    choices = db.execute(
        "SELECT name,implicit,issue_id FROM issues WHERE service_id=? AND state='active' ORDER BY position,issue_id",
        (service,),
    ).fetchall()
    reserved = _reserved(db, service)
    names = set()
    present = set()
    for sid, user, name, state in db.execute("SELECT service_id,user_id,local_name,state FROM memberships"):
        if sid == service:
            present.add(user)
        elif sid in services and state == "active":
            names.add(name)
    existing = []
    sources = {}
    for (sid, mid), row in pair_members(db, services).items():
        name = row["local_name"]
        if (sid == service or not row["telegram_id"] or row["user_id"] in present
                or normalized_name(name) in reserved or name.strip() != name or _SUFFIX.search(name)):
            continue
        tasks = [task["name"] for task in _tasks(db, sid, mid)]
        source = {"service_id": sid, "membership_id": mid, "local_name": name}
        revision = _digest([actor, service, source, _target(db, source), tasks])
        existing.append({"membership_id": mid, "local_name": name, "service_name": services[sid][0],
                         "tasks": tasks, "revision": revision})
        sources[mid] = (row, revision)
    return {
        "issue_ids": [choice[2] for choice in choices],
        "tasks": [choice[0] for choice in choices], "implicit": bool(choices and choices[0][1]),
        "existing": existing, "names": sorted(names),
    }, reserved, sources


@cache
def _casefold_exceptions():
    """Only the characters where Unicode folding differs from per-character lowercase."""
    return {c: c.casefold() for c in map(chr, range(sys.maxunicode + 1)) if c.lower() != c.casefold()}


def create_options(registry, db, actor, service):
    options = _options(registry, db, actor, service)[0]
    if options["names"]:
        options["fold"] = _casefold_exceptions()
    return options


def create_member(registry, actor, service, payload):
    """Revalidate the whole selection under the same write lock as the insert."""
    with registry._connection(actor=actor, origin="team_create") as db:
        db.execute("BEGIN IMMEDIATE")
        registry._require_service_editor(db, actor, service)
        backfill_catalog(db)
        options, reserved, sources = _options(registry, db, actor, service)
        requested = payload.get("tasks")
        if (type(requested) is not list or not requested or any(type(t) is not str for t in requested)
                or len(requested) != len(set(requested)) or not set(requested) <= set(options["tasks"])):
            raise ValueError
        # Cached clients still send labels alone. Current clients also pin each
        # selected issue to its ID so a renamed/recreated task cannot take its place.
        if "issue_ids" in payload:
            ids = payload["issue_ids"]
            catalog = dict(zip(options["issue_ids"], options["tasks"]))
            if (type(ids) is not list or any(type(i) is not int for i in ids)
                    or [catalog.get(i) for i in ids] != requested):
                raise ValueError("Список задач изменился. Обновите команду.")
        tasks = [] if options["implicit"] else [t for t in options["tasks"] if t in requested]
        alias = _label(payload.get("short_name", ""), SHORT_NAME_LIMIT, required=False)
        limit = payload.get("month_max")
        if "month_max" in payload and (type(limit) is not int or not 1 <= limit <= 5):
            raise ValueError
        extra = payload.keys() - {"action", "tasks", "issue_ids", "short_name", "month_max"}
        source = None
        if "source_membership_id" in payload:
            mid = payload["source_membership_id"]
            if extra != {"source_membership_id", "revision"} or type(mid) is not int:
                raise ValueError
            if mid not in sources:
                raise PermissionError
            source, revision = sources[mid]
            if revision != payload["revision"] or not can_add(db, service, source):
                raise StaleCard
            name = source["local_name"]
        else:
            if (extra - {"name", "bind", "separate"} or type(payload.get("bind")) is not bool
                    or type(payload.get("separate", False)) is not bool):
                raise ValueError
            name = _label(payload.get("name"), 80, required=True)
            if not payload.get("separate") and normalized_name(name) in map(normalized_name, options["names"]):
                raise NameConflict("В другом служении есть тёзка. Проверьте, что это разные люди.")
        if len(alias or name) > SHORT_NAME_LIMIT:
            raise ValueError
        if normalized_name(name) in reserved or (alias and normalized_name(alias) in reserved):
            raise NameConflict("Имя уже встречается в составе или графике. Проверьте карточку или уточните имя.")
        args = actor, service, name
        if source:
            linked = roster_entry(db, source["service_id"], mid)
            if not linked or linked["telegram_id"] != source["telegram_id"]:
                raise StaleCard
            username = linked["username"]
            registry.bind_service_member(*args, source["telegram_id"], username, from_readiness=True, connection=db)
        registry.set_service_member_tasks(*args, tasks, connection=db)
        if alias:
            registry.set_service_member_short_name(*args, alias, connection=db)
        if limit is not None:
            registry.set_service_member_limit(*args, (0, limit), connection=db)
        backfill_catalog(db)
        # Follow the row written in this transaction to its own catalog entry.
        link = db.execute(
            "SELECT membership_id FROM identity_sources WHERE service_id=? AND source_table='service_members' "
            "AND source_key=json_array(?) AND retired_at IS NULL", (service, name),
        ).fetchone()
        entry = link and pair_members(db, [service]).get((service, link[0]))
        if not entry or (source and entry["user_id"] != source["user_id"]) or (not source and entry["telegram_id"]):
            raise StaleCard
        membership = entry["membership_id"]
        registry._audit(db, actor, "team_member_created", service, {
            "origin": "team_editor", "membership_id": membership, "source_membership_id": payload.get("source_membership_id"),
            "tasks": requested, "short_name": alias, "month_max": limit,
        })
        info = binding_info(registry, db, actor, membership) if payload.get("bind") else {}
        return {"saved": True, "membership_id": membership, "local_name": name, "telegram": info}

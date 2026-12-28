"""Resolve web team additions and pairs from the current, permission-scoped registry snapshot."""
from __future__ import annotations

import json
import re


def editable_services(registry, db, actor):
    result = {}
    for sid, name, enabled in db.execute(
        "SELECT id,name,enabled FROM services WHERE archived=0 ORDER BY name,id"
    ):
        try:
            registry._require_service_editor(db, actor, sid)
        except PermissionError:
            continue
        result[sid] = (name, enabled)
    return result


def pair_members(db, services):
    """A pair needs one unambiguous roster row. A Telegram account is optional."""
    members = {}
    for sid in services:
        for row in db.execute(
            "SELECT m.membership_id,m.user_id,m.local_name,r.telegram_id "
            "FROM memberships m JOIN service_members r ON r.service_id=m.service_id AND r.name=m.local_name "
            "JOIN identity_sources x ON x.service_id=m.service_id AND x.membership_id=m.membership_id "
            "LEFT JOIN user_accounts a ON a.account_id=x.account_id AND a.user_id=m.user_id "
            "WHERE m.service_id=? AND m.state='active' AND x.retired_at IS NULL "
            "AND x.source_table='service_members' AND x.source_key=json_array(r.name) "
            "AND ((r.telegram_id IS NULL AND x.account_id IS NULL) OR "
            "(a.valid_to IS NULL AND a.provider='telegram' AND a.external_id=CAST(r.telegram_id AS TEXT))) "
            "AND NOT EXISTS (SELECT 1 FROM responsible_contacts c WHERE c.service_id=r.service_id "
            "AND (c.name=r.name OR c.telegram_id=r.telegram_id) "
            "AND (c.name!=r.name OR c.telegram_id IS NOT r.telegram_id)) "
            "AND NOT EXISTS (SELECT 1 FROM identity_sources y LEFT JOIN identity_review v "
            "ON v.source_id=y.source_id AND v.resolved_at IS NULL "
            "AND (r.telegram_id IS NOT NULL OR v.reason!='no_verified_account') "
            "WHERE y.service_id=m.service_id AND y.membership_id=m.membership_id AND y.retired_at IS NULL "
            "AND (v.source_id IS NOT NULL OR (y.source_table='service_members' AND y.source_id!=x.source_id))) "
            "ORDER BY m.local_name,m.membership_id", (sid,),
        ):
            members[sid, row["local_name"]] = row
    return members


def pair_options(db, services, members, user):
    """Free candidates and symmetric current links only. Hidden links still occupy both endpoints."""
    pairs = {(s, n): (p, other) for s, n, p, other in db.execute(
        "SELECT service_id,name,peer_service_id,peer_name FROM member_together"
    )}
    reverse = {target: source for source, target in pairs.items()}
    occupied = pairs.keys() | reverse.keys()
    options = {
        key: {"service_id": key[0], "service_name": services[key[0]][0], "local_name": key[1],
              "membership_id": member["membership_id"]}
        for key, member in members.items() if member["user_id"] != user
    }
    free = [row for key, row in options.items() if key not in occupied and services[key[0]][1]]

    def populate(section):
        key = section["service_id"], section["local_name"]
        partner = pairs.get(key)
        current = options.get(partner) if pairs.get(partner) == key else None
        paired = key in occupied
        eligible = section["membership_id"] is None or (
            key in members and members[key]["membership_id"] == section["membership_id"]
        )
        hidden = any(peer and peer[0] not in services for peer in (partner, reverse.get(key)))
        can_pair = eligible and (not paired or current is not None)
        section.update(
            paired=paired, can_pair=can_pair, pair_hidden=hidden,
            peer_id=current["membership_id"] if current and can_pair else None,
            peers=([*free, current] if current else free) if can_pair else [],
        )
    return populate


def snapshot_keys(raw):
    """Only a readable day → task → list of assignees can rule out a name collision."""
    try:
        days = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(days, dict):
        return None
    labels = set()
    for day, tasks in days.items():
        if not day.strip() or not isinstance(tasks, dict):
            return None
        for task, keys in tasks.items():
            if not task.strip() or not isinstance(keys, list):
                return None
            if any(not isinstance(key, str) or not key.strip() for key in keys):
                return None
            labels.update(keys)
    return labels


def can_add(db, sid, source):
    """Binding is insert-only here. Reusing an unowned label could claim someone else's schedule."""
    name, account = source["local_name"], source["telegram_id"]
    if account is None:
        return False  # A local pair does not establish identity for another service.
    params = {"sid": sid, "name": name, "account": account, "user": source["user_id"]}
    if not name or name != name.strip() or db.execute(
        "SELECT 1 FROM service_members WHERE service_id=:sid AND (name=:name OR telegram_id=:account) "
        "UNION ALL SELECT 1 FROM responsible_contacts WHERE service_id=:sid AND (name=:name OR telegram_id=:account) "
        "UNION ALL SELECT 1 FROM username_bindings WHERE service_id=:sid AND name=:name "
        "UNION ALL SELECT 1 FROM memberships WHERE service_id=:sid AND user_id=:user "
        "AND (state!='inactive' OR local_name!=:name) "
        "UNION ALL SELECT 1 FROM memberships WHERE service_id=:sid AND local_name=:name AND user_id!=:user LIMIT 1",
        params,
    ).fetchone():
        return False
    # A previous exclusion or short label predating the catalog has no proven owner.
    if db.execute(
        "SELECT 1 FROM service_member_exclusions WHERE service_id=? AND name=? "
        "UNION ALL SELECT 1 FROM service_display_names WHERE service_id=? AND name=?",
        (sid, name, sid, name),
    ).fetchone() and not db.execute(
        "SELECT 1 FROM memberships WHERE service_id=? AND user_id=? AND local_name=?",
        (sid, source["user_id"], name),
    ).fetchone():
        return False
    pattern = re.compile(re.escape(name) + r"(?: · (?:\d+|без Telegram))?")
    for slots, approved in db.execute(
        "SELECT slots_json,approved_json FROM schedule_plans WHERE service_id=?", (sid,),
    ):
        for raw in (slots,) if approved is None else (slots, approved):
            keys = snapshot_keys(raw)
            if keys is None or any(pattern.fullmatch(key) for key in keys):
                return False
    return True

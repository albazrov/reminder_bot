"""Resolve web team additions and pairs from the current, permission-scoped registry snapshot."""
from __future__ import annotations

import json
import re

from . import member_key_migration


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


def alias_join(db):
    """Use ownership-checked aliases unless inside a legacy/uncommitted roster edit."""
    projected = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='identity_projection'"
    ).fetchone()
    if projected and not db.execute(
        "SELECT 1 FROM identity_pending WHERE source IN "
        "('service_members','responsible_contacts','service_display_names')"
    ).fetchone():
        return ("LEFT JOIN membership_aliases d ON d.service_id=m.service_id "
                "AND d.membership_id=m.membership_id AND d.name=m.local_name ")
    if projected and member_key_migration.installed(db):
        return (f"LEFT JOIN {member_key_migration.alias_source(db)} d ON d.service_id=m.service_id "
                "AND d.membership_id=m.membership_id AND d.name=m.local_name ")
    return ("LEFT JOIN service_display_names d ON d.service_id=m.service_id AND d.name=m.local_name "
            "AND NOT EXISTS (SELECT 1 FROM memberships sibling WHERE sibling.service_id=m.service_id "
            "AND sibling.local_name=m.local_name AND sibling.membership_id!=m.membership_id "
            "AND sibling.state='active') ")


def membership_alias(db, service, membership):
    row = db.execute(
        "SELECT d.short_name FROM memberships m " + alias_join(db) +
        "WHERE m.service_id=? AND m.membership_id=?", (service, membership),
    ).fetchone()
    return row[0] or "" if row else ""


def roster_join(db, source="x"):
    """Match the scoped membership. The label only selects an alias of that owner."""
    join = f"JOIN service_members r ON r.service_id={source}.service_id "
    if member_key_migration.installed(db):
        join += f"AND r.membership_id={source}.membership_id "
    return join + f"AND r.name=json_extract({source}.source_key,'$[0]') "


def roster_entry(db, service, membership):
    """Resolve the current legacy row from a scoped membership, never from a UI label."""
    rows = db.execute(
        "SELECT r.name,r.telegram_id,r.username FROM identity_sources x "
        "JOIN memberships m USING(service_id,membership_id,user_id) "
        + roster_join(db) +
        "LEFT JOIN user_accounts a ON a.account_id=x.account_id AND a.user_id=x.user_id "
        "WHERE x.service_id=? AND x.membership_id=? AND m.state='active' "
        "AND x.source_table='service_members' AND x.retired_at IS NULL "
        "AND ((r.telegram_id IS NULL AND x.account_id IS NULL) OR "
        "(a.valid_to IS NULL AND a.provider='telegram' AND a.external_id=CAST(r.telegram_id AS TEXT)))",
        (service, membership),
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def pair_members(db, services):
    """A pair needs one unambiguous roster row. A Telegram account is optional."""
    members = {}
    for sid in services:
        for row in db.execute(
            "SELECT m.service_id,m.membership_id,m.user_id,m.local_name,r.telegram_id "
            "FROM memberships m JOIN identity_sources x USING(service_id,membership_id,user_id) "
            + roster_join(db) +
            "LEFT JOIN user_accounts a ON a.account_id=x.account_id AND a.user_id=m.user_id "
            "WHERE m.service_id=? AND m.state='active' AND x.retired_at IS NULL "
            "AND x.source_table='service_members' AND r.name=m.local_name "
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
            members[sid, row["membership_id"]] = row
    return members


def pair_options(db, services, members, user):
    """Free candidates and symmetric current links only. Hidden links still occupy both endpoints."""
    # Resolve each legacy endpoint via its current source, never by matching
    # a display label against another card. Keep inaccessible peers occupied.
    pairs = {}
    blocked = set()
    projected = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='together_links'"
    ).fetchone()
    # During batch edits the projection is refreshed only at commit. The
    # audit of the new values must see the links just written in this batch.
    if projected and db.execute(
        "SELECT 1 FROM identity_pending WHERE source='member_together'"
    ).fetchone():
        projected = False
    if projected:
        for sid, mid, other, peer in db.execute(
            "SELECT service_id,membership_id,peer_service_id,peer_membership_id "
            "FROM together_links WHERE valid_to IS NULL"
        ):
            pairs[sid, mid] = (other, peer)
            pairs[other, peer] = (sid, mid)
    endpoints = (
        "SELECT service_id,membership_id,peer_service_id,peer_membership_id FROM member_together"
        if member_key_migration.installed(db) else
        "SELECT t.service_id,x.membership_id,t.peer_service_id,y.membership_id "
        "FROM member_together t "
        "LEFT JOIN identity_sources x ON x.service_id=t.service_id AND x.source_table='service_members' "
        "AND x.retired_at IS NULL AND x.source_key=json_array(t.name) "
        "LEFT JOIN identity_sources y ON y.service_id=t.peer_service_id AND y.source_table='service_members' "
        "AND y.retired_at IS NULL AND y.source_key=json_array(t.peer_name)"
    )
    for sid, mid, other, peer in db.execute(endpoints):
        left, right = (sid, mid), (other, peer)
        if mid is None or peer is None or (projected and pairs.get(left) != right):
            blocked.update(k for k in (left, right) if k[1] is not None)
        elif not projected:
            pairs[left] = right
    reverse = {target: source for source, target in pairs.items()}
    occupied = pairs.keys() | reverse.keys() | blocked
    options = {
        key: {"service_id": key[0], "service_name": services[key[0]][0], "local_name": member["local_name"],
              "membership_id": member["membership_id"]}
        for key, member in members.items() if member["user_id"] != user
    }
    free = [row for key, row in options.items() if key not in occupied and services[key[0]][1]]

    def populate(section):
        key = section["service_id"], section["membership_id"]
        partner = pairs.get(key)
        current = options.get(partner) if pairs.get(partner) == key else None
        paired = key in occupied
        eligible = section["membership_id"] is None or key in members
        hidden = any(peer and peer[0] not in services for peer in (partner, reverse.get(key)))
        can_pair = eligible and key not in blocked and (not paired or current is not None)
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

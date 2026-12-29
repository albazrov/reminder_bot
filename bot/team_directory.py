"""Read-only team projections for the bot and the isolated migration rehearsal."""
from __future__ import annotations

import sqlite3

from .service_registry import ServiceRegistry
from .together_approval import _source_months


def _workload_account(db, service, membership):
    """Both ends of a cross-service summary need an unambiguous current binding."""
    accounts = db.execute(
        "SELECT DISTINCT a.external_id FROM identity_sources x JOIN user_accounts a ON a.account_id=x.account_id "
        "WHERE x.service_id=? AND x.membership_id=? AND x.retired_at IS NULL AND a.valid_to IS NULL "
        "AND a.provider='telegram'", (service, membership),
    ).fetchall()
    if len(accounts) != 1 or db.execute(
        "SELECT 1 FROM identity_sources x JOIN identity_review r USING(source_id) "
        "WHERE x.membership_id=? AND x.retired_at IS NULL AND r.resolved_at IS NULL", (membership,),
    ).fetchone():
        return None
    return int(accounts[0][0])


def _workload(registry, db, service, membership, month):
    """Compare the live planner view on the copy. Never backfill historical IDs from these keys."""
    from .schedule_plan import _effective_plan_assignments, membership_calendar

    account = _workload_account(db, service, membership)
    if account is None:
        return None
    if registry._has_identity_projection(db):
        dates, _ = membership_calendar(db, service, month)
        return sorted(day.isoformat() for day in dates.get(membership, ()))
    people = registry.readiness_people(service, connection=db)
    owners = [p for p in people if p["telegram_id"] == account and p["in_roster"]]
    if len(owners) != 1:
        return None
    owner = owners[0]
    if sum(p["name"] == owner["name"] for p in people) != 1:
        return None
    dates = set()
    for source in sorted(_source_months(month)):
        plan = registry.get_schedule_plan(service, source, connection=db)
        if not plan or not plan["approved"]:
            continue
        for sunday in plan["approved"]:
            # Keep external substitutes separate even when their label equals a local roster key.
            warnings = {}
            assignments = _effective_plan_assignments(
                registry, plan, people, keyed=True, source_sunday=sunday, connection=db,
                replacement_people={}, overview_warnings=warnings,
            )
            if any(day.isoformat()[:7] == month for day, _ in warnings):
                return None
            for day, tasks in assignments.items():
                if day.isoformat()[:7] == month and any(owner["key"] in keys for keys in tasks.values()):
                    dates.add(day.isoformat())
    return sorted(dates)


def _tasks(db, service_id, membership_id):
    tasks = db.execute(
        "SELECT DISTINCT i.issue_id, i.name, i.position FROM membership_issues l JOIN issues i "
        "ON i.service_id=l.service_id AND i.issue_id=l.issue_id "
        "WHERE l.service_id=? AND l.membership_id=? AND i.state='active' "
        "AND l.origin IN ('roster','contact','implicit') ORDER BY i.position, i.issue_id",
        (service_id, membership_id),
    )
    return [{"issue_id": t[0], "name": t[1]} for t in tasks]


def team_card(registry: ServiceRegistry, db: sqlite3.Connection, actor_id: int, service_id: str,
              membership_id: int, month: str) -> dict:
    """Scope entry by membership, then recheck access for each editable section in one snapshot."""
    if not db.in_transaction:
        raise sqlite3.ProgrammingError("Team card requires a consistent transaction")
    if type(actor_id) is not int or actor_id <= 0 or type(membership_id) is not int:
        raise PermissionError
    ServiceRegistry._require_service_editor(db, actor_id, service_id)
    _source_months(month)  # Validate even when there are no other services.
    anchor = db.execute(
        "SELECT m.user_id FROM memberships m JOIN services s ON s.id=m.service_id "
        "WHERE m.service_id=? AND m.membership_id=? AND m.state='active' AND s.archived=0",
        (service_id, membership_id),
    ).fetchone()
    if not anchor:
        raise PermissionError
    verified_entry = _workload_account(db, service_id, membership_id) is not None
    sections, other = [], []
    for row in db.execute(
        "SELECT m.service_id, s.name, m.membership_id, m.local_name, m.day_offset, m.month_min, m.month_max "
        "FROM memberships m JOIN services s ON s.id=m.service_id "
        "WHERE m.user_id=? AND m.state='active' AND s.archived=0 ORDER BY s.name, s.id", (anchor[0],),
    ):
        try:
            ServiceRegistry._require_service_editor(db, actor_id, row["service_id"])
        except PermissionError:
            dates = None
            if verified_entry:
                dates = _workload(registry, db, row["service_id"], row["membership_id"], month)
            other.append({"name": row["name"], "dates": dates, "days": len(dates) if dates is not None else None})
            continue
        sections.append({**dict(row), "tasks": _tasks(db, row["service_id"], row["membership_id"])})
    return {"memberships": sections, "other_services": other}


def compare_rosters(registry: ServiceRegistry, db: sqlite3.Connection) -> dict[str, int]:
    """Compare active, account-bound entries without matching by name or reporting private data."""
    if not db.in_transaction:
        raise sqlite3.ProgrammingError("Roster comparison requires a consistent transaction")
    totals = {"matched": 0, "different": 0, "unlinked_legacy": 0, "unlinked_catalog": 0}
    for service, in db.execute("SELECT id FROM services WHERE archived=0"):
        old = {}
        for person in registry.readiness_people(service, connection=db):
            if not person["in_roster"]:
                continue
            if not person["telegram_id"]:
                totals["unlinked_legacy"] += 1
                continue
            old[person["telegram_id"]] = set(person["tasks"])
        new = {}
        for membership, account in db.execute(
            "SELECT DISTINCT m.membership_id, a.external_id FROM memberships m "
            "LEFT JOIN user_accounts a ON a.user_id=m.user_id AND a.provider='telegram' AND a.valid_to IS NULL "
            "WHERE m.service_id=? AND m.state='active'", (service,),
        ):
            if account is None:
                totals["unlinked_catalog"] += 1
                continue
            new[int(account)] = {task["name"] for task in _tasks(db, service, membership)}
        for account in old.keys() | new.keys():
            totals["matched" if old.get(account) == new.get(account) else "different"] += 1
    return totals

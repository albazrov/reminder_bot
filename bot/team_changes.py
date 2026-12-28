"""Transactional team edits on a database with the #198 catalog."""
from __future__ import annotations

import hashlib
import json
import re
import uuid

from .identity_catalog import backfill_catalog
from .personal_delivery import draft_owner_accounts
from .service_registry import ServiceRegistry
from .team_directory import _workload, team_card
from .team_links import can_add, editable_services, membership_alias, pair_members, pair_options, roster_entry


class StaleCard(ValueError):
    """The reviewed card or one of its dependencies changed."""


class _UnverifiedDraftOwner(StaleCard):
    """The account history cannot establish who owns a draft assignment."""


def _target(db, section):
    service, key = section["service_id"], section["membership_id"]
    rows = db.execute(
        "SELECT source_id,source_table,source_version FROM identity_sources "
        "WHERE service_id=? AND membership_id=? AND retired_at IS NULL ORDER BY source_id",
        (service, key),
    ).fetchall()
    if sum(row["source_table"] == "service_members" for row in rows) != 1 or db.execute(
        "SELECT 1 FROM identity_review r JOIN identity_sources x USING(source_id) "
        "WHERE x.membership_id=? AND x.retired_at IS NULL AND r.resolved_at IS NULL "
        "AND r.reason!='no_verified_account'", (key,),
    ).fetchone() or db.execute(
        # A reviewed conflict can remain in the legacy tables. Their task writer deletes
        # contacts by either label or account, so both must match before it can run.
        "SELECT 1 FROM service_members r JOIN responsible_contacts c ON r.service_id=c.service_id "
        "WHERE r.service_id=? AND r.name=? AND (c.name=r.name OR c.telegram_id=r.telegram_id) "
        "AND (c.name!=r.name OR c.telegram_id IS NOT r.telegram_id)", (service, section["local_name"]),
    ).fetchone():
        raise StaleCard("Сначала уточните запись участника в составе.")
    return [(row["source_id"], row["source_version"]) for row in rows]


def _digest(evidence):
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def _draft_rows(db, service):
    return db.execute(
        "SELECT month,slots_json,editor_owners_json,editor_draft,approved_json,"
        "approved_one_off_json,approved_exceptions_json FROM schedule_plans WHERE service_id=? ORDER BY month",
        (service,),
    )


def _revision(db, section):
    service, name = section["service_id"], section["local_name"]
    pair = db.execute(
        "SELECT service_id,name,peer_service_id,peer_name,created_at FROM member_together "
        "WHERE (service_id=? AND name=?) OR (peer_service_id=? AND peer_name=?) ORDER BY service_id,name",
        (service, name, service, name),
    ).fetchall()
    # A new draft or new owner must invalidate a pending exclusion even if the date did not change.
    plans = [tuple(row) for row in _draft_rows(db, service)]
    evidence = [
        plans,
        {k: v for k, v in section.items() if k != "peers"},
        _target(db, section), [tuple(row) for row in pair],
        [tuple(row) for row in db.execute(
            "SELECT tasks_json,week_tasks_json,tasks_manual FROM service_members WHERE service_id=? AND name=?",
            (service, name),
        )],
    ]
    return _digest(evidence)


def _identity(db, membership):
    return db.execute(
        "SELECT u.user_id,u.display_name FROM memberships m JOIN users u USING(user_id) "
        "WHERE m.membership_id=?", (membership,),
    ).fetchone()


def _choices(db, sid):
    return [dict(row) for row in db.execute(
        "SELECT issue_id,name FROM issues WHERE service_id=? AND state='active' AND implicit=0 "
        "ORDER BY position,issue_id", (sid,),
    )]


def editable_card(registry, db, actor, service, membership, month):
    card = team_card(registry, db, actor, service, membership, month)
    user, display_name = _identity(db, membership)
    services = editable_services(registry, db, actor)
    members = pair_members(db, services)
    links = pair_options(db, services, members, user)
    for section in card["memberships"]:
        sid = section["service_id"]
        section["short_name"] = membership_alias(db, sid, section["membership_id"])
        section["choices"] = _choices(db, sid)
        section["dates"] = _workload(registry, db, sid, section["membership_id"], month)
        links(section)
        section["can_exclude"] = True
        try:
            _require_pair_access(registry, db, actor, sid, section["local_name"])
        except PermissionError:
            section["can_exclude"] = False
        try:
            section["revision"] = _revision(db, section)
        except StaleCard:
            section["revision"] = None
        if section["revision"] and section["can_exclude"]:
            try:
                section["draft_sundays"] = _check_draft_owners(db, sid, section["local_name"])
            except StaleCard as exc:
                section["unverified_draft_owner"] = isinstance(exc, _UnverifiedDraftOwner)
                section["draft_sundays"] = None
                section["can_exclude"] = False

    anchor = next(s for s in card["memberships"] if s["membership_id"] == membership)
    try:
        registry._require_super_admin(db, actor)
    except PermissionError:
        pass
    else:
        card["global_name"] = display_name
        card["global_revision"] = _digest([user, display_name, membership, anchor["revision"]])

    card["additions"] = []
    source = members.get((service, membership))
    if source and source["membership_id"] == membership and anchor["revision"]:
        for sid, (title, enabled) in services.items():
            if not enabled or not can_add(db, sid, source):
                continue
            name = source["local_name"]
            option = {
                "service_id": sid, "name": title, "membership_id": None, "local_name": name,
                "short_name": registry.service_display_names(sid, connection=db).get(name, ""),
                "tasks": [], "choices": _choices(db, sid), "dates": [], "can_exclude": False,
                "day_offset": None, "month_min": None, "month_max": None,
            }
            links(option)
            option["revision"] = _digest([anchor["revision"], {k: v for k, v in option.items() if k != "peers"}])
            card["additions"].append(option)
    return card


def _task_names(db, section, requested):
    choices = {t["issue_id"]: t["name"] for t in section["choices"]}
    if (not choices or type(requested) is not list
            or any(type(i) is not int or i not in choices for i in requested)
            or len(set(requested)) != len(requested)):
        raise ValueError("Проверьте список задач служения.")
    # Editing active tasks must not erase a temporarily disabled assignment.
    old = db.execute(
        "SELECT DISTINCT i.name,i.state FROM membership_issues l JOIN issues i "
        "ON i.service_id=l.service_id AND i.issue_id=l.issue_id "
        "WHERE l.membership_id=? AND l.origin IN ('roster','contact') AND i.state!='active'",
        (section["membership_id"],),
    ).fetchall()
    if any(row["state"] == "historical" for row in old):
        raise StaleCard("В составе есть архивная задача. Уточните допуски.")
    return [name for key, name in choices.items() if key in requested] + [r["name"] for r in old]


def _require_pair_access(registry, db, actor, service, name):
    for peer, in db.execute(
        "SELECT peer_service_id FROM member_together WHERE service_id=? AND name=? "
        "UNION SELECT service_id FROM member_together WHERE peer_service_id=? AND peer_name=?",
        (service, name, service, name),
    ):
        registry._require_service_editor(db, actor, peer)


def _check_draft_owners(db, service, name, kept=()):
    """Return all affected Sunday blocks. Abort if the remover would also match a namesake."""
    from .schedule_plan import _approved_identities

    account, = db.execute(
        "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?", (service, name),
    ).fetchone()
    accounts = None
    suffix = re.compile(re.escape(name) + r" · (\d+|без Telegram)")
    sundays = set()
    for row in _draft_rows(db, service):
        affected = [(day, task, key, match)
                    for day, tasks in json.loads(row["slots_json"]).items()
                    for task, keys in tasks.items() if task not in kept
                    for key in keys if (match := suffix.fullmatch(key)) or key == name]
        if not affected:
            continue
        if accounts is None:
            accounts = draft_owner_accounts(db, account) if account else (None,)
            if not accounts or accounts[0] != account:
                raise _UnverifiedDraftOwner("Сначала уточните привязку участника.")
            suffixes = {str(value or "без Telegram") for value in accounts}
        owners = row["editor_owners_json"]
        if owners is not None:
            identities = json.loads(owners)
        else:
            # Approval clears editor_owners. Retained slots still have their
            # approved owners, including exceptions on other duties that day.
            identities = _approved_identities({
                "approved": json.loads(row["approved_json"] or "{}"),
                "approved_one_off": json.loads(row["approved_one_off_json"] or "[]"),
                "approved_exceptions": json.loads(row["approved_exceptions_json"] or "[]"),
            }, ())
        conflicts = {(item["sunday"], item["task"], item["key"]) for item in identities
                     if item["telegram_id"] not in accounts}
        # Like schedule_editor._draft_view, legacy editor drafts translate
        # the same retained key across the entire working copy.
        aliases = {key for _, _, key in conflicts} if owners is None and row["editor_draft"] else set()
        for day, task, key, match in affected:
            if ((match and match[1] not in suffixes)
                    or (day, task, key) in conflicts or key in aliases):
                raise StaleCard("В черновике есть назначение другого участника с таким именем.")
            sundays.add(day)
    return sorted(sundays)


def _apply(registry, db, actor, section, fields):
    service, name = section["service_id"], section["local_name"]
    if section["membership_id"] is not None:
        linked = roster_entry(db, service, section["membership_id"])
        if not linked or linked["name"] != name:
            raise StaleCard("Состав изменился. Откройте карточку заново.")
    args = actor, service, name
    if "exclude" in fields:
        if fields != {"exclude": True} or fields["exclude"] is not True:
            raise ValueError("Исключение подтверждается отдельно.")
        _require_pair_access(registry, db, actor, service, name)
        _check_draft_owners(db, service, name)
        registry.remove_service_member(*args, connection=db)
        return
    if fields.keys() - {"short_name", "day_offset", "limit", "issue_ids", "peer_id"}:
        raise ValueError("Неизвестный параметр карточки.")
    if "peer_id" in fields:
        _require_pair_access(registry, db, actor, service, name)
        if not section["can_pair"]:
            raise PermissionError
        target = fields["peer_id"]
        peer_service = peer_name = None
        if target is not None:
            if type(target) is not int:
                raise ValueError("Выберите участника.")
            peer = next((p for p in section["peers"] if p["membership_id"] == target), None)
            if not peer:
                raise PermissionError
            peer_service = peer["service_id"]
            linked = roster_entry(db, peer_service, target)
            if not linked or linked["name"] != peer["local_name"]:
                raise StaleCard("Связанный участник изменился. Откройте карточку заново.")
            peer_name = linked["name"]
        if target == section["peer_id"]:
            raise ValueError("Связь не изменилась.")
        registry.set_member_together(*args, peer_service, peer_name, connection=db)
    if "short_name" in fields:
        registry.set_service_member_short_name(*args, fields["short_name"], connection=db)
    if "day_offset" in fields:
        registry.set_service_member_day(*args, fields["day_offset"], connection=db)
    if "limit" in fields:
        limit = fields["limit"]
        if limit is not None and (type(limit) is not list or len(limit) != 2):
            raise ValueError("Укажите минимум и максимум.")
        registry.set_service_member_limit(*args, tuple(limit) if limit is not None else None, connection=db)
    if "issue_ids" in fields:
        names = _task_names(db, section, fields["issue_ids"])
        _check_draft_owners(db, service, name, names)
        registry.set_service_member_tasks(*args, names, connection=db)


def _values(section):
    return {"day_offset": section["day_offset"], "limit": [section["month_min"], section["month_max"]],
            "peer_id": section["peer_id"], "short_name": section["short_name"],
            "issue_ids": [t["issue_id"] for t in section["tasks"]]}


def _parse_changes(registry, db, actor, card, changes):
    permitted = {s["membership_id"]: s for s in card["memberships"]}
    additions = {s["service_id"]: s for s in card["additions"]}
    pending = []
    new_name = None
    for change in changes:
        if type(change) is not dict:
            raise ValueError("Неверная структура правки.")
        if set(change) == {"global_name", "revision"}:
            registry._require_super_admin(db, actor)
            if new_name is not None or change["revision"] != card["global_revision"]:
                raise StaleCard("Общее имя изменилось. Откройте карточку заново.")
            value = change["global_name"]
            if type(value) is not str or not value.isprintable() or not 1 <= len(value.strip()) <= 80:
                raise ValueError("Введите общее имя от 1 до 80 символов.")
            new_name = " ".join(value.split())
            continue
        if set(change) == {"add_service_id", "revision", "fields"}:
            sid = change["add_service_id"]
            if type(sid) is not str:
                raise ValueError("Выберите служение.")
            registry._require_service_editor(db, actor, sid)
            if sid not in additions:
                raise StaleCard("Состав изменился. Откройте карточку заново.")
            section = additions.pop(sid)
        elif set(change) == {"membership_id", "revision", "fields"}:
            key = change["membership_id"]
            if type(key) is not int or key not in permitted:
                raise PermissionError
            section = permitted.pop(key)
        else:
            raise ValueError("Неверная структура правки.")
        if not section["revision"] or section["revision"] != change["revision"]:
            raise StaleCard("Карточка изменилась. Откройте её заново.")
        fields = change["fields"]
        if type(fields) is not dict:
            raise ValueError("Неверные поля.")
        if section["membership_id"] is None:
            if "exclude" in fields:
                raise ValueError("Нельзя исключить новое участие.")
        elif not fields:
            raise ValueError("Нет изменений.")
        pending.append((section, fields))

    return pending, new_name


def _add_memberships(registry, db, actor, service, membership, pending):
    additions = [s for s, _ in pending if s["membership_id"] is None]
    if not additions:
        return
    # Bind before an exclusion in the same batch can remove the original account.
    linked = roster_entry(db, service, membership)
    if not linked or linked["telegram_id"] is None:
        raise StaleCard("Не удалось подтвердить привязку участника.")
    account, username = linked["telegram_id"], linked["username"]
    for section in additions:
        registry.bind_service_member(
            actor, section["service_id"], section["local_name"], account, username,
            from_readiness=True, connection=db,
        )


def _audit_memberships(registry, db, actor, user, month, batch, pending):
    updated = {}
    for section, fields in pending:
        sid, mid = section["service_id"], section["membership_id"]
        before = _values(section) if mid is not None else None
        after = None
        if "exclude" not in fields:
            if not updated:
                row = db.execute(
                    "SELECT membership_id FROM memberships WHERE service_id=? AND user_id=? AND state='active'",
                    (sid, user),
                ).fetchone()
                if not row:
                    raise StaleCard("Не удалось подтвердить участие в служении.")
                saved = editable_card(registry, db, actor, sid, row[0], month)
                updated = {s["service_id"]: s for s in saved["memberships"]}
            if (sid not in updated or (mid is not None and mid != updated[sid]["membership_id"])
                    or (mid is None and not updated[sid]["revision"])):
                raise StaleCard("Участник изменился. Откройте карточку заново.")
            mid = updated[sid]["membership_id"]
            after = _values(updated[sid])
        registry._audit(db, actor, "team_card_saved", sid, {
            "origin": "team_editor", "batch": batch, "membership_id": mid,
            "revision": section["revision"], "before": before, "after": after,
        })


def save_card(registry: ServiceRegistry, actor: int, service: str, membership: int, month: str,
              changes: list[dict]) -> str:
    """Commit a batch once. The caller supplies the authenticated actor, never a client role."""
    if type(changes) is not list or not changes:
        raise ValueError("Нет изменений.")
    with registry._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        registry._require_service_editor(db, actor, service)
        backfill_catalog(db)
        card = editable_card(registry, db, actor, service, membership, month)
        user, old_name = _identity(db, membership)
        pending, new_name = _parse_changes(registry, db, actor, card, changes)
        batch = uuid.uuid4().hex
        if new_name is not None:
            db.execute("UPDATE users SET display_name=? WHERE user_id=?", (new_name, user))
            registry._audit(db, actor, "team_card_saved", None, {
                "origin": "team_editor", "batch": batch, "membership_id": membership,
                "revision": card["global_revision"], "before": {"global_name": old_name},
                "after": {"global_name": new_name},
            })
        _add_memberships(registry, db, actor, service, membership, pending)
        for section, fields in pending:
            _apply(registry, db, actor, section, fields)
        backfill_catalog(db)
        _audit_memberships(registry, db, actor, user, month, batch, pending)
        return batch

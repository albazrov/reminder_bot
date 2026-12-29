"""One reviewed Telegram binding for every current source of a catalog user."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from .team_links import alias_join, roster_join
from . import member_key_migration
from .identity_catalog import _digest, _json, backfill_catalog
from .service_registry import _utc_now


_STALE = "Карточка изменилась. Откройте её заново и проверьте аккаунт."
_ACCESS = "Для смены Telegram обратитесь к суперадминистратору."
_AMBIGUOUS = "Сначала уточните запись участника в составе."
_ACTION = "team_telegram_bound"


@dataclass
class _Snapshot:
    info: dict
    user: int
    name: str
    members: list
    account: int | None
    telegram: int | None


def binding_account(db, membership_id):
    """Internal profile lookup. The caller has already checked access to this card."""
    rows = db.execute(
        "SELECT DISTINCT a.external_id FROM memberships m "
        "JOIN identity_sources x USING(service_id,membership_id,user_id) "
        "JOIN user_accounts a USING(user_id,account_id) "
        "WHERE m.membership_id=? AND m.state='active' AND x.retired_at IS NULL "
        "AND a.provider='telegram' AND a.valid_to IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM identity_sources y JOIN identity_review r USING(source_id) "
        "WHERE y.membership_id=m.membership_id AND y.retired_at IS NULL AND r.resolved_at IS NULL)",
        (membership_id,),
    ).fetchall()
    return int(rows[0][0]) if len(rows) == 1 else None


def _seen(db, telegram):
    row = db.execute(
        "SELECT username FROM seen_usernames WHERE telegram_id=? ORDER BY seen_at DESC LIMIT 1", (telegram,),
    ).fetchone()
    if row:
        return "" if row[0].startswith("~") else row[0]
    return None


def _members(db, user):
    # A retained Excel row still carries a working Telegram ID even after leaving
    # the list. An excluded membership with no live source is history only.
    return db.execute(
        "SELECT m.membership_id,m.service_id,m.local_name,m.state,s.name,s.archived,"
        "r.telegram_id,r.username,r.tasks_json,r.week_tasks_json,r.tasks_manual,d.short_name "
        "FROM memberships m JOIN services s ON s.id=m.service_id "
        "LEFT JOIN identity_sources src ON src.service_id=m.service_id AND src.membership_id=m.membership_id "
        "AND src.user_id=m.user_id AND src.source_table='service_members' AND src.retired_at IS NULL "
        "AND src.source_key=json_array(m.local_name) "
        "LEFT " + roster_join(db, "src")
        + alias_join(db) +
        "WHERE m.user_id=? AND (m.state!='inactive' OR EXISTS (SELECT 1 FROM identity_sources x "
        "WHERE x.membership_id=m.membership_id AND x.retired_at IS NULL)) ORDER BY s.name,s.id,m.membership_id",
        (user,),
    ).fetchall()


def _snapshot(registry, db, actor, membership_id):
    if (type(actor) is not int or not 0 < actor < 2**63 or type(membership_id) is not int
            or not 0 < membership_id < 2**63):
        raise PermissionError(_ACCESS)
    anchor = db.execute(
        "SELECT m.user_id,m.service_id,m.local_name,u.display_name,u.state FROM memberships m "
        "JOIN users u USING(user_id) JOIN services s ON s.id=m.service_id "
        "WHERE m.membership_id=? AND m.state='active' AND s.archived=0", (membership_id,),
    ).fetchone()
    if not anchor:
        raise PermissionError(_ACCESS)
    user, service, name, display, state = anchor
    registry._require_service_editor(db, actor, service)
    members = _members(db, user)
    accounts = db.execute(
        "SELECT account_id,external_id FROM user_accounts "
        "WHERE user_id=? AND provider='telegram' AND valid_to IS NULL", (user,),
    ).fetchall()
    account, telegram = (accounts[0][0], int(accounts[0][1])) if len(accounts) == 1 else (None, None)
    info = dict(bound=bool(accounts), username="", can_bind=False, revision=None, admin_warning=False, services=[])
    snapshot = _Snapshot(info, user, name, members, account, telegram)
    for member in members:
        try:
            registry._require_service_editor(db, actor, member["service_id"])
        except PermissionError:
            return snapshot
    info["services"] = [m["name"] for m in members]
    sources = db.execute(
        "SELECT x.membership_id,x.source_id,x.source_version,x.account_id,x.source_json,r.reason "
        "FROM identity_sources x LEFT JOIN identity_review r ON r.source_id=x.source_id AND r.resolved_at IS NULL "
        "WHERE x.user_id=? AND x.retired_at IS NULL ORDER BY x.source_id", (user,),
    ).fetchall()
    names = {m["membership_id"]: m["local_name"] for m in members}
    if (len(accounts) > 1 or state == "inactive" or (account and state != "active")
            or any(m["state"] == "review" for m in members)
            or (telegram and db.execute(
                "SELECT 1 FROM user_accounts WHERE provider='telegram' AND external_id=? AND user_id!=?",
                (str(telegram), user),
            ).fetchone())
            or {r["membership_id"] for r in sources} != names.keys()
            or any(r["account_id"] != account or json.loads(r["source_json"])["name"] != names[r["membership_id"]]
                   or (r["reason"] and (account or r["reason"] != "no_verified_account")) for r in sources)):
        return snapshot

    pairs = []
    for member in members:
        sid, local = member["service_id"], member["local_name"]
        if ((member["tasks_json"] is not None and member["telegram_id"] != telegram) or db.execute(
            "SELECT 1 FROM responsible_contacts WHERE service_id=? AND name=? AND telegram_id IS NOT ? "
            "UNION ALL SELECT 1 FROM service_members WHERE service_id=? AND telegram_id=? AND name!=?",
            (sid, local, telegram, sid, telegram, local),
        ).fetchone()):
            return snapshot
        pairs.extend(tuple(row) for row in db.execute(
            "SELECT * FROM member_together WHERE (service_id=? AND name=?) OR (peer_service_id=? AND peer_name=?) "
            "ORDER BY service_id,name", (sid, local, sid, local),
        ))
    if telegram:
        username = _seen(db, telegram)
        if username is None:
            username = next((m["username"] for m in members if m["username"]), "")
        info["username"] = username
        info["admin_warning"] = bool(db.execute(
            "SELECT 1 FROM super_admins WHERE telegram_id=? UNION ALL "
            "SELECT 1 FROM service_admins WHERE telegram_id=?", (telegram, telegram),
        ).fetchone())
    info["revision"] = _digest(_json([
        actor, membership_id, user, display, state, account, telegram, info,
        [tuple(m) for m in members], [tuple(r) for r in sources], pairs,
    ]))
    info["can_bind"] = True
    return snapshot


def binding_info(registry, db, actor, membership_id):
    """Only public card data. Never expose the ID, account history or a foreign service."""
    return _snapshot(registry, db, actor, membership_id).info


def _review(registry, db, actor, membership_id, revision, new_id, username):
    if (type(new_id) is not int or not 0 < new_id < 2**52 or not isinstance(username, str)
            or not re.fullmatch(r"[a-zA-Z0-9_]{0,32}", username)):
        raise ValueError("Выберите пользователя кнопкой Telegram.")
    backfill_catalog(db)
    snapshot = _snapshot(registry, db, actor, membership_id)
    info = snapshot.info
    if not info["services"]:
        raise PermissionError(_ACCESS)
    if not info["can_bind"]:
        raise ValueError(_AMBIGUOUS)
    if revision != info["revision"]:
        raise ValueError(_STALE)
    if new_id == snapshot.telegram:
        raise ValueError("Это уже привязанный аккаунт. Выберите другой.")
    history = db.execute(
        "SELECT account_id,user_id,valid_to FROM user_accounts "
        "WHERE provider='telegram' AND external_id=? ORDER BY account_id", (str(new_id),),
    ).fetchall()
    if any(user != snapshot.user or end is None for _, user, end in history):
        raise ValueError("Этот аккаунт уже связан с другим участником. Выберите другой.")
    if snapshot.telegram and db.execute(
        "SELECT 1 FROM user_notification_prefs WHERE actor_id=? "
        "UNION ALL SELECT 1 FROM user_reminder_texts WHERE actor_id=? "
        "UNION ALL SELECT 1 FROM user_month_summaries WHERE telegram_id=?", (new_id, new_id, new_id),
    ).fetchone():
        raise ValueError("У нового аккаунта есть личные настройки. Обратитесь к суперадминистратору.")
    token = _digest(_json([revision, new_id, username, _seen(db, new_id), [tuple(r) for r in history]]))
    return snapshot, token


def _confirmation(snapshot, new_id, username):
    info, old_id = snapshot.info, snapshot.telegram
    old_name = info["username"]
    suffix = not username or (old_id and (not old_name or username.casefold() == old_name.casefold()))
    digits = 4
    while old_id and str(old_id)[-digits:] == str(new_id)[-digits:]:
        digits += 1

    def label(name, telegram):
        handle = "@" + name if name else "Без имени"
        return f"{handle} (…{str(telegram)[-digits:]})" if suffix else handle

    lines = [f"🔄 Сменить аккаунт Telegram · {snapshot.name}?" if old_id
             else f"➕ Привязать Telegram · {snapshot.name}?"]
    if old_id:
        lines.append("Было · " + label(old_name, old_id))
    lines.extend(["Станет · " + label(username, new_id), "Служения · " + ", ".join(info["services"])])
    if old_id:
        lines.append("Старый аккаунт больше не получит личные напоминания.")
    if info["admin_warning"]:
        lines.append("⚠️ У старого аккаунта останутся права администратора. Отзовите их отдельно.")
    lines.append("Попросите участника открыть бота с нового аккаунта и нажать /start.")
    lines.append("График, история назначений и связи «Вместе» сохранятся.")
    return "\n".join(lines)


def preview_binding(registry, actor, membership_id, revision, new_id, username):
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        snapshot, token = _review(registry, db, actor, membership_id, revision, new_id, username)
        db.rollback()
        return {"text": _confirmation(snapshot, new_id, username), "token": token}


def _apply(registry, db, actor, snapshot, new_id, username):
    old_id = snapshot.telegram
    # Seed the stable owner before backfill. Otherwise a previously unseen ID
    # creates a different user, invalidates the membership and raises account_changed.
    account = registry._open_telegram_account(db, snapshot.user, new_id, snapshot.account)
    now = _utc_now()
    for member in snapshot.members:
        service, name = member["service_id"], member["local_name"]
        updated = db.execute(
            "UPDATE service_members SET telegram_id=?,username=?,updated_at=? "
            "WHERE service_id=? AND telegram_id IS ? AND EXISTS ("
            "SELECT 1 FROM identity_sources x WHERE x.service_id=service_members.service_id "
            "AND x.membership_id=? AND x.user_id=? AND x.retired_at IS NULL "
            "AND x.source_table='service_members' AND x.source_key=json_array(service_members.name)"
            + (" AND x.membership_id=service_members.membership_id" if member_key_migration.installed(db) else "")
            + ")",
            (new_id, username, now, service, old_id, member["membership_id"], snapshot.user),
        )
        if updated.rowcount != int(member["tasks_json"] is not None):
            raise ValueError(_STALE)
        if old_id:
            # bind_service_member cleans up unbound rules. Move existing rows in
            # place instead, keeping the rule IDs and every original receipt.
            db.execute(
                "UPDATE responsible_contacts SET telegram_id=?,username=?,updated_by=?,updated_at=? "
                "WHERE service_id=? AND telegram_id=? AND EXISTS ("
                "SELECT 1 FROM identity_sources x WHERE x.service_id=responsible_contacts.service_id "
                "AND x.membership_id=? AND x.user_id=? AND x.retired_at IS NULL "
                "AND x.source_table='responsible_contacts' "
                "AND x.source_key=json_array(responsible_contacts.task,responsible_contacts.telegram_id))",
                (new_id, username, actor, now, service, old_id, member["membership_id"], snapshot.user),
            )
            for table in ("user_notification_prefs", "user_reminder_texts"):
                db.execute(f"UPDATE {table} SET actor_id=? WHERE service_id=? AND actor_id=?",
                           (new_id, service, old_id))
        else:
            for task in json.loads(member["tasks_json"]):
                registry._write_contact(db, actor, service, task, name, new_id, username)
        registry._check_binding_pairs(db, service, new_id)
        registry._drop_username_binding(db, service, name)
    if old_id:
        db.execute("UPDATE user_month_summaries SET telegram_id=?,updated_at=? WHERE telegram_id=?",
                   (new_id, now, old_id))
    registry._observe_username(db, new_id, username)
    return account


def confirm_binding(registry, actor, membership_id, revision, new_id, username, token):
    """Revalidate the complete selection inside the same transaction as the dual write."""
    with registry._connection(actor=actor, origin=_ACTION) as db:
        db.execute("BEGIN IMMEDIATE")
        snapshot, expected = _review(registry, db, actor, membership_id, revision, new_id, username)
        if token != expected:
            raise ValueError(_STALE)
        account = _apply(registry, db, actor, snapshot, new_id, username)
        move = (snapshot.telegram, account) if snapshot.telegram is not None else None
        backfill_catalog(db, contact_rebind=move)
        saved = _snapshot(registry, db, actor, membership_id)
        ids = [m["membership_id"] for m in snapshot.members]
        if (not saved.info["can_bind"] or saved.user != snapshot.user or saved.account != account
                or ids != [m["membership_id"] for m in saved.members]):
            raise ValueError(_AMBIGUOUS)
        registry._audit(db, actor, _ACTION, None, {
            "origin": "team_editor", "user_id": snapshot.user, "membership_ids": ids,
            "before": snapshot.account, "after": account, "revision": revision,
        })

"""Private, short-lived handoff from the authenticated team editor to the same bot."""
from __future__ import annotations

import asyncio
import re
import secrets
from time import monotonic

from aiogram.exceptions import TelegramAPIError


def _account(registry, actor, service, membership):
    from .team_binding import binding_account, binding_info

    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        registry._require_service_editor(db, actor, service)
        if type(membership) is not int or not db.execute(
            "SELECT 1 FROM memberships WHERE membership_id=? AND service_id=? AND state='active'",
            (membership, service),
        ).fetchone():
            raise PermissionError
        info = binding_info(registry, db, actor, membership)
        if not info["can_bind"]:
            return None
        account = binding_account(db, membership)
        if not account:
            return None
        observed = db.execute(
            "SELECT username,seen_at FROM seen_usernames WHERE telegram_id=?", (account,),
        ).fetchone()
        return account, tuple(observed) if observed else None


def _record_profile(registry, actor, service, membership, prior, username):
    from .team_binding import binding_account, binding_info

    with registry._connection(notify=False) as db:
        db.execute("BEGIN IMMEDIATE")
        registry._require_service_editor(db, actor, service)
        account, expected = prior
        if (binding_account(db, membership) != account
                or not binding_info(registry, db, actor, membership)["can_bind"]):
            return
        observed = db.execute(
            "SELECT username,seen_at FROM seen_usernames WHERE telegram_id=?", (account,),
        ).fetchone()
        if (tuple(observed) if observed else None) == expected:
            registry._observe_username(db, account, username)
            return True


async def refresh_profile(registry, bot, actor, service, membership, cache):
    prior = await asyncio.to_thread(_account, registry, actor, service, membership)
    if prior is None:
        return
    account = prior[0]
    now = monotonic()
    if cache.get(account, 0) > now:
        return
    if len(cache) >= 1024:
        cache.clear()
    cache[account] = now + 60
    try:
        chat = await asyncio.wait_for(bot.get_chat(account), timeout=3)
    except (TelegramAPIError, asyncio.TimeoutError, OSError):
        return  # Unreachable or deleted is not confirmation of a username change.
    if chat.id == account and chat.type == "private":
        changed = await asyncio.to_thread(
            _record_profile, registry, actor, service, membership, prior, chat.username or "",
        )
        if changed:
            registry.profile_generation += 1


def issue_link(registry, actor, membership, revision, bot_name):
    if not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", bot_name or ""):
        return None
    token = secrets.token_urlsafe(18)
    if not hasattr(registry, "_team_links"):
        registry._team_links = {}
    registry._team_links[actor] = (token, membership, revision, monotonic() + 600)
    return f"https://t.me/{bot_name}?start=bind_{token}"


def take_link(registry, actor, token):
    links = getattr(registry, "_team_links", {})
    entry = links.get(actor)
    if not entry or entry[0] != token:
        return None
    del links[actor]
    return entry[1:] if entry[3] > monotonic() else None


def check_link(registry, actor, membership, revision):
    from .team_binding import binding_info

    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        info = binding_info(registry, db, actor, membership)
        if not info["can_bind"] or not revision or revision != info["revision"]:
            raise PermissionError
        return db.execute("SELECT local_name FROM memberships WHERE membership_id=?", (membership,)).fetchone()[0]

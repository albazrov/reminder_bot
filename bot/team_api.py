"""Authenticated team editor for the embedded server."""
import asyncio
import sqlite3
from contextlib import AsyncExitStack
from pathlib import Path

from aiohttp import web
from aiogram.exceptions import TelegramAPIError

from . import team_telegram

from .editor_bridge import checked_request, error
from .identity_catalog import backfill_catalog
from .readiness import service_lock
from .service_registry import ServiceRegistry
from .team_changes import StaleCard, editable_card, save_card
from .team_create import NameConflict, create_member, create_options


def _check_access(registry, actor, service):
    with registry._connection(notify=False) as db:
        registry._require_service_editor(db, actor, service)


def _execute(registry, actor, service, month, payload):
    action = payload["action"]
    if action == "create":
        return create_member(registry, actor, service, payload)
    if action == "save" and set(payload) == {"action", "membership_id", "changes"}:
        batch = save_card(registry, actor, service, payload["membership_id"], month, payload["changes"])
        return {"saved": True, "batch": batch}
    with registry._connection(notify=False) as db:
        db.execute("BEGIN IMMEDIATE")
        registry._require_service_editor(db, actor, service)
        if not db.execute("SELECT 1 FROM services WHERE id=? AND archived=0", (service,)).fetchone():
            raise PermissionError
        backfill_catalog(db)
        if action == "create_options" and set(payload) == {"action"}:
            return create_options(registry, db, actor, service)
        if action == "list" and set(payload) == {"action"}:
            return {"members": [dict(row) for row in db.execute(
                "SELECT membership_id,local_name FROM memberships "
                "WHERE service_id=? AND state='active' ORDER BY local_name,membership_id", (service,),
            )]}
        if action == "directory" and set(payload) == {"action"}:
            people = {}
            services = {}
            enabled = set()
            for row in db.execute(
                "SELECT s.id,s.name,s.enabled,m.user_id,m.membership_id,m.local_name,d.short_name,u.display_name,"
                "EXISTS (SELECT 1 FROM super_admins WHERE telegram_id=:actor) AS is_super "
                "FROM services s LEFT JOIN memberships m ON m.service_id=s.id AND m.state='active' "
                "LEFT JOIN users u ON u.user_id=m.user_id "
                "LEFT JOIN service_display_names d ON d.service_id=s.id AND d.name=m.local_name "
                "WHERE s.archived=0 AND (EXISTS (SELECT 1 FROM super_admins WHERE telegram_id=:actor) "
                "OR EXISTS (SELECT 1 FROM service_admins a WHERE a.service_id=s.id AND a.telegram_id=:actor)) "
                "ORDER BY s.name,s.id,m.local_name,m.membership_id", {"actor": actor},
            ):
                services[row["id"]] = row["name"]
                if row["enabled"]:
                    enabled.add(row["id"])
                if row["membership_id"] is None:
                    continue
                person = people.setdefault(row["user_id"], {
                    "local_name": row["display_name"] if row["is_super"] else row["local_name"],
                    "entries": [],
                })
                person["entries"].append({key: row[key] for key in ("id", "membership_id", "local_name", "short_name")})
            return {"members": list(people.values()), "services": services, "enabled": sorted(enabled)}
        if action == "load" and set(payload) == {"action", "membership_id"}:
            from .team_binding import binding_info
            card = editable_card(registry, db, actor, service, payload["membership_id"], month)
            card["telegram"] = binding_info(registry, db, actor, payload["membership_id"])
            return card
        raise ValueError


def install_team_routes(app, registry, token, tz, *, bot=None):
    """Use the bot loop for scheduler callbacks, even when SQLite runs in a worker."""
    loop = asyncio.get_running_loop()
    callback = registry.on_change
    worker = ServiceRegistry(registry.path, on_change=(
        (lambda: loop.call_soon_threadsafe(callback)) if callback else None
    ))
    lock = asyncio.Lock()
    profiles = {}

    async def handle(raw, args):
        actor, service, _, payload = args
        loading = payload["action"] == "load" and set(payload) == {"action", "membership_id"}
        if lock.locked():
            return error(409, "Карточка обновляется. Повторите позже.")
        try:
            if bot is not None and loading:
                await team_telegram.refresh_profile(registry, bot, actor, service, payload["membership_id"], profiles)
            async with lock, AsyncExitStack() as stack:
                if payload["action"] in ("save", "create"):
                    # One batch can touch multiple services, including both ends of a pair.
                    await asyncio.to_thread(_check_access, worker, args[0], args[1])
                    targets = [service] if payload["action"] == "create" else sorted(
                        s["id"] for s in await asyncio.to_thread(worker.list_services)
                    )
                    for sid in targets:
                        guard = service_lock(sid)
                        if guard.locked():
                            return error(409, "График обновляется. Повторите позже.")
                        await stack.enter_async_context(guard)
                task = asyncio.create_task(asyncio.to_thread(_execute, worker, *args))
                try:
                    result = await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.gather(task, return_exceptions=True)
                    raise
            if loading or (payload["action"] == "create" and payload.get("bind")):
                info = result["telegram"]
                revision = info.pop("revision", None)
                if info["can_bind"] and revision and bot is not None:
                    try:
                        me = await asyncio.wait_for(bot.me(), timeout=3)
                        info["link"] = team_telegram.issue_link(
                            registry, actor, payload["membership_id"] if loading else result["membership_id"],
                            revision, me.username,
                        )
                    except (TelegramAPIError, asyncio.TimeoutError, OSError):
                        pass
        except PermissionError:
            return error(403, "Нет доступа к участнику или служению.")
        except NameConflict as exc:
            return error(409, str(exc))
        except StaleCard:
            return error(409, "Обновите карточку и проверьте состав.")
        except (ValueError, TypeError, OverflowError):
            return error(400, "Проверьте выбранные настройки.")
        except sqlite3.Error:
            return error(503, "Карточка временно недоступна.")
        return web.json_response(result)

    async def team(request):
        return await checked_request(request, token, tz, handle)

    async def asset(request):
        name = request.match_info["name"]
        filename, mime = {
            "team": ("team.html", "text/html"),
            "team.js": ("team.js", "application/javascript"),
            "team.css": ("team.css", "text/css"),
        }[name]
        return web.Response(body=(Path(__file__).with_name("report_assets") / filename).read_bytes(),
                            content_type=mime, charset="utf-8")

    app.router.add_get(r"/reports/{name:team(?:\.(?:js|css))?}", asset)
    app.router.add_post("/reports/team-api", team)

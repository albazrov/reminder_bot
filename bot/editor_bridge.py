"""Shared editor handler for embedded HTTP and legacy Unix socket mode."""
import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime

from aiohttp import ClientError, ClientSession, ClientTimeout, UnixConnector, web

LIMIT = 128 * 1024
logger = logging.getLogger(__name__)


def socket_path(path):
    return str(path.resolve(strict=True).with_suffix(".editor.sock"))


def error(status, text):
    return web.json_response({"error": text}, status=status)


def parse_request(raw, token, tz):
    from .report_server import telegram_actor

    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError
    actor = telegram_actor(obj.get("init_data"), token)
    if not actor:
        raise PermissionError
    service, month, payload = obj.get("service"), obj.get("month"), obj.get("payload")
    if not isinstance(service, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", service):
        raise ValueError
    if not isinstance(month, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
        raise ValueError
    now = datetime.now(tz)
    if not 0 <= (int(month[:4]) - now.year) * 12 + int(month[5:]) - now.month <= 2:
        raise ValueError
    if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
        raise ValueError
    return actor, service, month, payload


async def checked_request(request, token, tz, handle):
    if request.content_type != "application/json" or request.headers.get("Content-Encoding"):
        raise web.HTTPUnsupportedMediaType()
    raw = await request.read()
    try:
        args = parse_request(raw, token, tz)
    except PermissionError:
        return error(403, "Откройте редактор заново из Telegram.")
    except (ValueError, RecursionError, OverflowError):
        return error(400, "Проверьте служение, месяц и параметры запроса.")
    return await handle(raw, args)


async def forward(request, path, token, tz, slots):
    async def proxy(raw, args):
        try:
            async with slots, ClientSession(
                connector=UnixConnector(path=socket_path(path)), timeout=ClientTimeout(total=12),
            ) as client:
                async with client.post("http://localhost/editor", data=raw,
                                       headers={"Content-Type": "application/json"}) as response:
                    if response.content_type == "application/json":
                        return web.Response(body=await response.read(), status=response.status,
                                            content_type="application/json")
        except (ClientError, OSError, asyncio.TimeoutError):
            pass
        return error(503, "Редактор временно недоступен. Обновите график перед повтором.")
    return await checked_request(request, token, tz, proxy)


async def editor_handler(registry, bot, tz=None):
    from .schedule_editor import EditorConflict, execute
    from .service_registry import ServiceRegistry
    from .readiness import service_lock

    loop = asyncio.get_running_loop()
    callback = registry.on_change
    # Backup and scheduler callbacks create tasks on the polling loop.
    worker = ServiceRegistry(registry.path, on_change=(
        (lambda: loop.call_soon_threadsafe(callback)) if callback else None
    ))
    worker.schedule_source_key = getattr(registry, "schedule_source_key", None)
    if tz is not None:
        worker.timezone = tz
    from .editor_publication import Publications
    from .editor_replacement import Replacements
    replacements = Replacements()
    publications = Publications()
    username = (await bot.me()).username

    async def approve_and_stop(actor, service, month, payload):
        from . import readiness

        # Pin the run before the locked approval. The editor revision includes
        # its ID, so a concurrent restart rejects the entire write.
        run = await asyncio.to_thread(worker.get_readiness_run, service, month)
        result = await asyncio.to_thread(execute, worker, actor, service, month, payload)
        try:
            closed = registry.get_readiness_run_by_id(run["id"])
            if closed and closed["status"] == "closed" and closed["month"] == month:
                context = getattr(registry, "web_context", None)
                await readiness.finish_run(
                    bot, registry, closed, registry.get_service(service), tz,
                    getattr(context, "admin_id", actor), logger, 4096,
                    getattr(context, "load_upcoming_service_events", None),
                )
                current = registry.get_readiness_run_by_id(closed["id"])
                if current and not current["poll_stopped"]:
                    result["poll_stop_failed"] = True
        except Exception as exc:
            # Approval and closure have committed. The readiness tick retries unfinished steps.
            logger.warning("Не удалось завершить остановку опроса (%s)", type(exc).__name__)
            result["poll_stop_failed"] = True
        return result

    async def run(raw, args):
        actor, service, month, payload = args

        try:
            if payload["action"] in ("load", "preview", "picture", "history",
                                      "settings", "text_preview", "view_preview"):
                result = await asyncio.to_thread(execute, worker, actor, service, month, payload)
                if payload["action"] == "load" and result.get("tasks"):
                    from .schedule_style import editor_accents
                    try:
                        await asyncio.to_thread(editor_accents, worker, service, month, result["tasks"])
                    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                        logger.warning("Оформление редактора недоступно (%s)", type(exc).__name__)
                if not result.get("scopes"):
                    await asyncio.to_thread(worker.require_active_service_editor, actor, service)
            else:
                if service != "assembly" or payload["action"] not in ("save", "suggest"):
                    await asyncio.to_thread(worker.require_active_service_editor, actor, service)
                lock = service_lock(service)
                if lock.locked():
                    return error(409, "График обновляется. Повторите после завершения отправки.")
                # Publication releases the service lock before cleaning former chats.
                publishing = payload["action"] in ("publication_preview", "publication_send")
                async with nullcontext() if publishing else lock:
                    if publishing:
                        job = publications.handle(registry, bot, actor, service, month, payload)
                    elif payload["action"] in ("replacement_options", "replacement_preview", "replacement_commit"):
                        job = replacements.handle(registry, bot, actor, service, month, payload)
                    elif payload["action"] == "approve" and payload.get("stop_poll") is True:
                        job = approve_and_stop(actor, service, month, payload)
                    else:
                        job = asyncio.to_thread(execute, worker, actor, service, month, payload)
                    task = asyncio.create_task(job)
                    try:
                        result = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        # Socket disconnects do not stop a running SQLite transaction.
                        await asyncio.gather(task, return_exceptions=True)
                        raise
        except PermissionError:
            return error(403, "Нет доступа к этому служению.")
        except EditorConflict:
            return error(409, "График изменился. Обновите данные и сравните правки.")
        except ValueError as exc:
            return error(400, str(exc))
        except (KeyError, TypeError, IndexError, OverflowError):
            return error(400, "Проверьте выбранные назначения.")
        except Exception as exc:
            logger.error("Ошибка редактора графика (%s)", type(exc).__name__)
            return error(503, "Обновите график и проверьте, сохранились ли изменения.")
        if username and "has_approved" in result:
            links = result["links"] = {}
            actions = ["texts", "view", "repl"]
            if result["has_approved"]:
                actions.append("send")
            for action in actions:
                start = f"{action}_{month.replace('-', '')}_{service}"
                if len(start) <= 64:
                    links[action] = f"https://t.me/{username}?start={start}"
            if "send" in links:
                result["publish_url"] = links["send"]
        return web.json_response(result)

    return run


@asynccontextmanager
async def editor_bridge(registry, bot, token, tz, enabled):
    if not enabled:
        yield
        return
    run = await editor_handler(registry, bot, tz)

    async def endpoint(request):
        return await checked_request(request, token, tz, run)

    app = web.Application(client_max_size=LIMIT)
    app.router.add_post("/editor", endpoint)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    try:
        await runner.setup()
        path = socket_path(registry.path)
        await web.UnixSite(runner, path).start()
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.error("Сокет веб-редактора недоступен (%s)", type(exc).__name__)
    try:
        yield
    finally:
        await runner.cleanup()

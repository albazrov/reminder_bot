"""Loopback-only Mini App API for the bot and the standalone compatibility service."""
import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import stat
import time
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram.utils.web_app import check_webapp_signature
from aiohttp import web

from . import editor_bridge
from .config import load_credentials, load_timezone, service_registry_path
from .reminder_journal import receipt_file_path
from .reminder_history import legacy_receipts
from .reminder_forecast import forecast

PAGE_SIZE = 30
MAX_AGE = 3600
STATES = {
    "queue": ("queued", "send_retry"),
    "retry": ("send_retry", "delete_retry"),
    "sent": ("sent",),
    "pending": ("delete_pending", "delete_retry"),
    "deleted": ("deleted",),
    "missing": ("missing",),
    "error": ("send_failed", "delete_failed", "untracked"),
}


def telegram_actor(raw, token):
    if not isinstance(raw, str) or not raw or len(raw) > 8192:
        return False
    try:
        pairs = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=40)
        values = dict(pairs)
        if len(values) != len(pairs) or any(
            not re.fullmatch("[a-zA-Z0-9_]+", k) or not v or "\n" in v or "\r" in v for k, v in pairs
        ):
            return False
        if not check_webapp_signature(token, raw):
            return False
        age = time.time() - int(values["auth_date"])
        user = json.loads(values["user"])
        if (-30 <= age <= MAX_AGE and isinstance(user, dict)
                and type(user.get("id")) is int and 0 < user["id"] < 2**63
                and not user.get("is_bot")):
            return user["id"]
        return False
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def authorized(raw, token, admin_id):
    return admin_id > 0 and telegram_actor(raw, token) == admin_id


def report(path, query, tz):
    if set(query) - {"days", "service", "channel", "state", "page"}:
        raise ValueError
    days = int(query.get("days", 7))
    page = int(query.get("page", 0))
    channel = query.get("channel")
    state = query.get("state")
    if (days not in (1, 7, 14, 30, 90) or not 0 <= page <= 100000
            or channel and channel not in ("telegram", "max") or state and state not in STATES):
        raise ValueError
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    # Page by dispatch, not delivery. A filter must not split siblings or change
    # the common text, deadline or archive status. Old unlinked rows stand alone.
    scope = """WITH eligible AS (
        SELECT COALESCE(dispatch_key,id) AS dispatch
        FROM reminder_journal GROUP BY COALESCE(dispatch_key,id)
        HAVING MIN(COALESCE(queued_at,delete_at)) >= ?
    ), selected AS (
        SELECT j.id,j.status,j.sent_at,e.dispatch FROM reminder_journal j
        JOIN eligible e ON COALESCE(j.dispatch_key,j.id)=e.dispatch
        WHERE j.reason IS NOT 'superseded'"""
    args = [cutoff]
    for key, column in (("service", "service_id"), ("channel", "channel")):
        if query.get(key):
            scope += f" AND j.{column}=?"
            args.append(query[key])
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if channel == "max":
            # A historical mark is searchable, but is not a tracked MAX
            # delivery. Never carry the Telegram deletion into MAX totals.
            legacy = db.execute("""
                SELECT id FROM reminder_journal
                WHERE source='legacy' AND delete_at>=? AND (?='' OR service_id=?)
            """, (cutoff, query.get("service", ""), query.get("service", "")))
            ids = [row[0] for row in legacy if "max" in legacy_receipts(db, row[0])]
            scope += """ UNION ALL SELECT value,'legacy_mark',NULL,value FROM json_each(?)"""
            args.append(json.dumps(ids))
        scope += ") "
        # Match ServiceRegistry.list_services. Keep past deliveries in the
        # unfiltered report even when their service has since been archived.
        services = [dict(row) for row in db.execute(
            "SELECT id,name FROM services WHERE archived=0 ORDER BY name"
        )]
        counts = dict(db.execute(scope + "SELECT status,count(*) FROM selected GROUP BY status", args))
        totals = {k: sum(counts.get(s, 0) for s in states) for k, states in STATES.items()}
        accepted, all_cards = db.execute(
            scope + "SELECT count(sent_at),count(DISTINCT dispatch) FROM selected", args,
        ).fetchone()
        groups = "SELECT dispatch,min(id) AS first_id FROM selected GROUP BY dispatch"
        if state:
            groups += " HAVING MAX(status IN (" + ",".join("?" for _ in STATES[state]) + "))"
            args.extend(STATES[state])
        total = db.execute(scope + "SELECT count(*) FROM (" + groups + ")", args).fetchone()[0]
        page_keys = db.execute(scope + groups + " ORDER BY first_id DESC LIMIT ? OFFSET ?",
                               (*args, PAGE_SIZE, page * PAGE_SIZE)).fetchall()
        cards = [_card(db, key["dispatch"], channel) for key in page_keys]
        return dict(services=services, counts=totals, accepted=accepted, cards=cards, timezone=str(tz),
                    total=total, all_cards=all_cards, page_size=PAGE_SIZE)


def _shared_status(rows):
    if any(row["status"] in ("queued", "send_retry") for row in rows):
        return "sent" if any(row["sent_at"] for row in rows) else "queued"
    # A rejected attempt never created a message in the chat.
    delivered = [row for row in rows if row["status"] != "send_failed"]
    if delivered and all(row["status"] in ("deleted", "missing") for row in delivered):
        return "deleted"
    return "sent" if delivered else "send_failed"


def _card(db, dispatch, channel):
    rows = [dict(row) for row in db.execute("""
        SELECT j.id,COALESCE(s.name,'Архив') service,j.reminder_id,j.event_date,j.channel,
               j.source,j.ttl_hours,j.status,j.queued_at,j.planned_at,j.sent_at,j.delete_at,
               j.next_attempt_at,j.attempts,j.finished_at,j.reason
        FROM reminder_journal j LEFT JOIN services s ON j.service_id=s.id
        WHERE COALESCE(j.dispatch_key,j.id)=? ORDER BY j.id""", (dispatch,))]
    first = rows[0]
    card = {k: first[k] for k in ("id", "service", "source", "reminder_id", "event_date", "queued_at", "ttl_hours")}
    if first["source"] == "legacy":
        card["legacy_receipts"] = {
            key: value for key, value in legacy_receipts(db, first["id"]).items()
            if not channel or key == channel
        }
        if channel == "max":
            return dict(card, deliveries=[], status="legacy_mark", ttl_hours=None)
    rows = [r for r in rows if r["reason"] != "superseded"]
    card["ttl_hours"] = rows[0]["ttl_hours"]
    card["status"] = _shared_status(rows)
    card["planned_at"] = first["planned_at"] or next((r["planned_at"] for r in rows if r["planned_at"]), None)
    start = card["planned_at"] or (first["queued_at"] if first["source"] == "manual" else None)
    if start and card["ttl_hours"]:
        deadline = datetime.fromisoformat(start) + timedelta(hours=card["ttl_hours"])
        card["planned_delete_at"] = deadline.isoformat(timespec="seconds")
    else:
        card["planned_delete_at"] = rows[0]["delete_at"]
    card["deliveries"] = []
    for row in rows:
        if channel and row["channel"] != channel:
            continue
        row["events"] = _history(db, row["id"])
        card["deliveries"].append(row)
    return card


def _history(db, delivery):
    # A repaired receipt may be inserted after deletion, and timestamps can
    # coincide or drift. Order lifecycle stages before timestamps and use the
    # same order for retries and for selecting the first and latest 100 events.
    return [dict(event) for event in db.execute("""
        WITH events AS (
            SELECT id, at, status, reason,
                   CASE status
                       WHEN 'queued' THEN 0
                       WHEN 'send_retry' THEN 1
                       WHEN 'send_failed' THEN 1
                       WHEN 'sent' THEN 2
                       WHEN 'delete_pending' THEN 3
                       WHEN 'deleted' THEN 5
                       WHEN 'missing' THEN 5
                       ELSE 4
                   END AS phase
            FROM reminder_journal_events WHERE delivery_id=?
        ), numbered AS (
            SELECT at, status, reason, row_number() OVER chronological AS position,
                   count(*) OVER () AS total,
                   CASE
                       WHEN status IN ('send_retry', 'send_failed', 'sent')
                           THEN count(*) FILTER (WHERE status='send_retry') OVER prior
                       WHEN status IN ('delete_retry', 'delete_failed', 'deleted', 'missing')
                           THEN count(*) FILTER (WHERE status='delete_retry') OVER prior
                   END AS retry
            FROM events
            WINDOW chronological AS (ORDER BY phase, at, id),
                   prior AS (chronological ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
        )
        SELECT at, status, reason, retry FROM numbered
        WHERE position=1 OR position>total-100
        ORDER BY position DESC""", (delivery,))]


def _deferred_times(path, db, delivery):
    keys = [r[0] for r in db.execute("""SELECT delivery_key FROM reminder_journal
        WHERE COALESCE(dispatch_key,id)=(
            SELECT COALESCE(dispatch_key,id) FROM reminder_journal WHERE id=?
        ) AND channel='telegram' AND delivery_key IS NOT NULL AND sent_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM telegram_pending_receipts WHERE delivery_id=reminder_journal.id)
        """, (delivery,))]
    if not keys:
        return {}
    spool = receipt_file_path(path)
    try:
        info = spool.lstat()
    except FileNotFoundError:
        return {}
    # Never create or repair the bot's private file from the read-only server.
    # An unreadable receipt is not evidence that the preview is still unsent.
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise PermissionError("Недоступны резервные квитанции Telegram")
    with closing(sqlite3.connect(spool.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as receipts:
        return dict(receipts.execute("SELECT key,sent FROM receipts WHERE key IN (SELECT value FROM json_each(?))",
                                     (json.dumps(keys),)))


def message_body(path, delivery):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        # Replay commits to the journal before removing the receipt. Read
        # the spool first, then take a fresh snapshot of the main database.
        deferred = _deferred_times(path, db, delivery)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = db.execute("""WITH deliveries AS (
            SELECT j.id,j.status,j.channel,j.body,COALESCE(j.sent_at,t.sent_at,m.sent_at,r.value) AS sent_at,
                   COALESCE(strftime('%Y-%m-%dT%H:%M:%S+00:00',COALESCE(t.sent_at,m.sent_at,r.value),'+7 days'),
                            j.body_until) AS body_until
            FROM reminder_journal j
            LEFT JOIN telegram_pending_receipts t ON t.delivery_id=j.id
            LEFT JOIN max_pending_receipts m ON m.delivery_id=j.id
            LEFT JOIN json_each(?) r ON j.sent_at IS NULL AND r.key=j.delivery_key
            WHERE COALESCE(j.dispatch_key,j.id)=(
                SELECT COALESCE(dispatch_key,id) FROM reminder_journal WHERE id=?
            ) AND j.reason IS NOT 'superseded'
        ) SELECT status,channel,sent_at,body_until,
                 CASE WHEN body_until>? OR (sent_at IS NULL AND body_until IS NULL
                           AND status IN ('queued','send_retry')) THEN body END AS body
          FROM deliveries ORDER BY id""", (json.dumps(deferred), delivery, now)).fetchall()
    if not rows:
        return None
    # Prefer the visible Telegram text, including subsequent edits. With MAX
    # alone, join all parts in order. Never mix texts from different channels.
    active = [r for r in rows if r["status"] != "send_failed"] or rows
    selected = min(active, key=lambda r: (not r["sent_at"], r["channel"] != "telegram"))
    parts = [r for r in active if r["channel"] == selected["channel"]]
    until = min((r["body_until"] for r in parts if r["body_until"]), default=None)
    expired = bool(until and until <= now)
    body = None
    if not expired and all(r["body"] is not None for r in parts):
        body = "\n".join(r["body"] for r in parts)
    from .reminder_links import message_fields
    return dict(status=_shared_status(rows), sent_at=selected["sent_at"], body_until=until,
                **message_fields(body), expired=expired)


@web.middleware
async def security(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = web.Response(status=exc.status)
    response.headers.update({
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; script-src 'self' https://telegram.org; "
                                   "style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                                   "frame-ancestors https://web.telegram.org https://*.telegram.org",
    })
    return response


def create_app(path, token, admin_id, tz, *, editor_handler=None, public_url=""):
    app = web.Application(middlewares=[security], client_max_size=editor_bridge.LIMIT)
    slots = asyncio.Semaphore(3)
    # Acquire this first so queued editor calls cannot occupy the last journal slot.
    editor_slots = asyncio.Semaphore(2)
    forecast_lock = asyncio.Lock()

    assets = Path(__file__).with_name("report_assets")

    async def asset(request):
        name = request.match_info.get("name", "index.html")
        if name == "editor":
            name = "editor.html"
        body = (assets / name).read_bytes()
        # mini_app.install adds its routes after create_app. Standalone servers
        # have neither the shared navigation assets nor the formation page.
        if name.endswith(".html") and not any(
            resource.canonical == "/reports/app-api" for resource in app.router.resources()
        ):
            body = b"".join(line for line in body.splitlines(keepends=True) if b"data-mini-app" not in line)
        return web.Response(body=body,
                            content_type={"index.html": "text/html", "report.css": "text/css",
                                          "report.js": "application/javascript", "editor.html": "text/html",
                                          "editor.js": "application/javascript", "editor.css": "text/css"}[name], charset="utf-8")

    async def data(request):
        if not authorized(request.headers.get("X-Telegram-Init-Data"), token, admin_id):
            raise web.HTTPForbidden()
        try:
            async with slots:
                if "delivery" in request.match_info:
                    result = await asyncio.to_thread(message_body, path, int(request.match_info["delivery"]))
                    if result is None:
                        raise web.HTTPNotFound()
                else:
                    result = await asyncio.to_thread(report, path, dict(request.query), tz)
        except ValueError:
            raise web.HTTPBadRequest() from None
        except (OSError, sqlite3.Error):
            raise web.HTTPServiceUnavailable() from None
        return web.json_response(result)

    async def editor(request):
        if editor_handler is None:
            return await editor_bridge.forward(request, path, token, tz, slots)

        async def run(raw, args):
            async with editor_slots, slots:
                return await editor_handler(raw, args)

        return await editor_bridge.checked_request(request, token, tz, run)

    async def upcoming(request):
        if not authorized(request.headers.get("X-Telegram-Init-Data"), token, admin_id):
            raise web.HTTPForbidden()
        try:
            async with forecast_lock, slots:
                result = await asyncio.to_thread(
                    forecast, path, dict(request.query), tz, admin_id=admin_id, public_url=public_url,
                )
        except ValueError:
            raise web.HTTPBadRequest() from None
        except (OSError, sqlite3.Error):
            raise web.HTTPServiceUnavailable() from None
        if result is None:
            raise web.HTTPNotFound()
        return web.json_response(result)

    app.router.add_post("/reports/editor-api", editor)
    app.router.add_get(r"/reports/{name:editor(?:\.(?:js|css))?}", asset)
    app.router.add_get("/reports/", asset)
    app.router.add_get(r"/reports/{name:report\.(?:js|css)}", asset)
    app.router.add_post("/reports/api", data)
    app.router.add_post("/reports/api/forecast", upcoming)
    app.router.add_post(r"/reports/api/{delivery:[1-9][0-9]{0,17}}/body", data)
    return app


@asynccontextmanager
async def bot_web(registry, bot, credentials, tz, *, team_enabled=False):
    """Serve both Mini Apps on the polling loop, or support a standalone frontend."""
    url = getattr(credentials, "report_url", None)
    port = getattr(credentials, "report_port", None)
    logger = logging.getLogger("reminder_bot.debug.web")
    if port and not url:
        logger.error("Встроенный API выключен. Для REMINDER_REPORT_PORT нужен корректный REMINDER_REPORT_URL.")
    if registry is None or not url:
        yield None
        return
    if not port:
        async with editor_bridge.editor_bridge(registry, bot, credentials.bot_token, tz, True):
            yield url
        return

    if not re.fullmatch(r"[0-9]{4,5}", port) or not 1024 <= int(port) <= 65535:
        logger.error("Встроенный API выключен. REMINDER_REPORT_PORT должен быть от 1024 до 65535.")
        yield None
        return

    handler = await editor_bridge.editor_handler(registry, bot, tz)
    app = create_app(registry.path, credentials.bot_token, credentials.admin_tg_id, tz,
                     editor_handler=handler, public_url=getattr(credentials, "yandex_public_url", ""))
    if team_enabled:
        from . import mini_app
        from .team_api import install_team_routes
        mini_app.install(app, registry, bot, credentials.bot_token, credentials.admin_tg_id, tz)
        install_team_routes(app, registry, credentials.bot_token, tz, bot=bot)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    try:
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", int(port)).start()
        except OSError as exc:
            # A web configuration error must not stop scheduled reminders.
            logger.error("Встроенный API недоступен на 127.0.0.1:%s (errno=%s)", port, exc.errno)
            url = None
        else:
            logger.info("Журнал и редактор запущены на 127.0.0.1:%s", port)
        yield url
    finally:
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("Нужен порт 1024–65535")
    credentials = load_credentials()
    app = create_app(service_registry_path(), credentials.bot_token,
                     credentials.admin_tg_id, load_timezone(), public_url=credentials.yandex_public_url)
    web.run_app(app, host="127.0.0.1", port=args.port, access_log=None)


if __name__ == "__main__":
    main()

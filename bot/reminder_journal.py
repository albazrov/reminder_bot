"""Delivery history for group reminders. Keep visible text for seven days, never store raw API errors."""
import asyncio
import html
import re
from datetime import datetime, time, timedelta, timezone


def planned_time(run_date, reminder_time, tz):
    scheduled = time(hour=int(reminder_time[:2]), minute=int(reminder_time[3:]))
    return datetime.combine(run_date, scheduled, tzinfo=tz)


def stamp(value=None):
    value = value or datetime.now(timezone.utc)
    if value.utcoffset() is None:
        raise ValueError("Укажите часовой пояс")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS reminder_journal (
        id INTEGER PRIMARY KEY, service_id TEXT NOT NULL, reminder_id INTEGER NOT NULL,
        event_date TEXT, channel TEXT NOT NULL CHECK(channel IN ('telegram','max')),
        source TEXT NOT NULL, ttl_hours INTEGER, status TEXT NOT NULL,
        chat_id INTEGER, message_id TEXT, queued_at TEXT, sent_at TEXT, delete_at TEXT,
        next_attempt_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, finished_at TEXT,
        reason TEXT, delivery_key TEXT UNIQUE,
        UNIQUE(channel,chat_id,message_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS max_expiry_warnings (
        delivery_id INTEGER PRIMARY KEY REFERENCES reminder_journal(id) ON DELETE CASCADE)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(reminder_journal)")}
    for name in ("body", "body_until", "dispatch_key", "planned_at"):
        if name not in columns:
            db.execute(f"ALTER TABLE reminder_journal ADD COLUMN {name} TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS journal_body_expiry ON reminder_journal(body_until) "
               "WHERE body IS NOT NULL")
    db.execute("""CREATE TABLE IF NOT EXISTS reminder_journal_events (
        id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL REFERENCES reminder_journal(id)
        ON DELETE CASCADE, at TEXT NOT NULL, status TEXT NOT NULL, reason TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS journal_history ON reminder_journal_events(delivery_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS journal_due ON reminder_journal(channel,status,delete_at)")
    db.execute("CREATE INDEX IF NOT EXISTS journal_dispatch ON reminder_journal(COALESCE(dispatch_key,id))")
    db.execute("CREATE INDEX IF NOT EXISTS journal_dates ON reminder_journal(queued_at)")
    # A previous release kept pending Telegram deletions, but no send timestamps.
    for row in db.execute("""SELECT x.* FROM group_reminder_message_expirations x
            WHERE NOT EXISTS (SELECT 1 FROM reminder_journal j WHERE j.channel='telegram'
            AND j.chat_id=x.chat_id AND j.message_id=CAST(x.message_id AS TEXT))""").fetchall():
        attach_telegram(db, row)


def visible_telegram_text(text):
    # The renderer escapes literal angle brackets before adding Telegram markup.
    return html.unescape(re.sub(r"<[^>]*>", "", text))


def set_body(db, delivery_id, text):
    db.execute("""UPDATE reminder_journal SET body=?,body_until=NULL
                  WHERE id=? AND sent_at IS NULL AND status IN ('queued','send_retry') AND body IS NOT ?""",
               (text, delivery_id, text))


def edited_telegram(db, key, text, now):
    row = db.execute("""SELECT id FROM reminder_journal WHERE channel='telegram'
        AND chat_id=? AND message_id=? AND body_until>? AND body IS NOT NULL""",
        (*key, stamp(now))).fetchone()
    if row:
        body = visible_telegram_text(text)
        if not db.execute("UPDATE reminder_journal SET body=? WHERE id=? AND body IS NOT ?",
                          (body, row[0], body)).rowcount:
            return
        db.execute("INSERT INTO reminder_journal_events(delivery_id,at,status) VALUES(?,?,'edited')",
                   (row[0], stamp(now)))


def recover_interrupted(registry):
    # Only the bot that acquired the PID lock can conclude the old worker is gone.
    with registry._connection(notify=False) as db:
        rows = db.execute("SELECT id FROM reminder_journal "
                          "WHERE channel='telegram' AND status='queued'").fetchall()
        for row in rows:
            failed(db, row[0], "interrupted")
        db.execute("""UPDATE max_messages SET parts_json=NULL
                      WHERE rejected=1 AND event_key LIKE 'manual:%' AND parts_json IS NOT NULL""")


def prune_bodies(registry, now):
    with registry._connection(notify=False) as db:
        db.execute("UPDATE reminder_journal SET body=NULL WHERE body IS NOT NULL AND body_until<=?",
                   (stamp(now),))


def event(db, delivery, status, reason=None, at=None):
    if reason and not re.fullmatch(r"[a-zA-Z0-9_]{1,48}", reason):
        reason = "unknown"
    db.execute("UPDATE reminder_journal SET status=?,reason=? WHERE id=?", (status, reason, delivery))
    db.execute("INSERT INTO reminder_journal_events(delivery_id,at,status,reason) VALUES(?,?,?,?)",
               (delivery, stamp(at), status, reason))


def enqueue(db, service_id, reminder_id, event_date, channel, source, ttl_hours, *, key=None, request_id=None, planned_at=None):
    if key is not None:
        existing = db.execute("SELECT id FROM reminder_journal WHERE delivery_key=?", (key,)).fetchone()
        if existing:
            return existing[0]
    now = datetime.now(timezone.utc)
    # Match the scheduler's delivery identity. Each manual confirmation has its own nonce.
    dispatch = None
    if source == "manual" and request_id:
        dispatch = f"manual:{service_id}:{reminder_id}:{request_id}"
    elif source == "auto" and event_date:
        dispatch = f"auto:{service_id}:{reminder_id}:{event_date}"
    delivery = db.execute("""INSERT INTO reminder_journal
        (service_id,reminder_id,event_date,channel,source,ttl_hours,status,queued_at,delivery_key,dispatch_key,planned_at)
        VALUES(?,?,?,?,?,?,'queued',?,?,?,?)""",
        (service_id, reminder_id, str(event_date) if event_date else None, channel, source,
         ttl_hours, stamp(now), key, dispatch, stamp(planned_at) if planned_at else None)).lastrowid
    event(db, delivery, "queued", at=now)
    return delivery


def sent(db, delivery, chat_id, message_id, sent_at=None):
    now = sent_at or datetime.now(timezone.utc)
    row = db.execute("SELECT * FROM reminder_journal WHERE id=?", (delivery,)).fetchone()
    if not row or row["sent_at"]:
        return
    mid = str(message_id) if message_id else None
    duplicate = mid and db.execute(
        "SELECT 1 FROM reminder_journal WHERE channel=? AND chat_id=? AND message_id=?",
        (row["channel"], chat_id, mid),
    ).fetchone()
    if duplicate:
        mid = None
    ttl = row["ttl_hours"]
    deadline = stamp(now + timedelta(hours=ttl)) if ttl and mid else None
    db.execute("""UPDATE reminder_journal SET chat_id=?,message_id=?,sent_at=?,delete_at=?
                  WHERE id=?""", (chat_id, mid, stamp(now), deadline, delivery))
    db.execute("UPDATE reminder_journal SET body_until=? WHERE id=? AND body IS NOT NULL",
               (stamp(now.astimezone(timezone.utc) + timedelta(days=7)), delivery))
    event(db, delivery, "sent", at=now)
    if not mid:
        event(db, delivery, "untracked", "duplicate_message_id" if duplicate else "no_message_id")
    elif deadline:
        if row["channel"] == "telegram":
            db.execute("""INSERT OR IGNORE INTO group_reminder_message_expirations
                (service_id,reminder_id,event_date,chat_id,message_id,delete_at)
                VALUES(?,?,?,?,?,?)""", (row["service_id"], row["reminder_id"], row["event_date"],
                                         chat_id, message_id, deadline))
        event(db, delivery, "delete_pending", at=now)


def failed(db, delivery, reason, *, retry=False):
    row = db.execute("SELECT sent_at FROM reminder_journal WHERE id=?", (delivery,)).fetchone()
    if row and not row[0]:
        if not retry:
            db.execute("UPDATE reminder_journal SET body_until=? WHERE id=? AND body IS NOT NULL",
                       (stamp(datetime.now(timezone.utc) + timedelta(days=7)), delivery))
        event(db, delivery, "send_retry" if retry else "send_failed", reason)


def attach_telegram(db, row):
    ref = (row["chat_id"], str(row["message_id"]))
    existing = db.execute("""SELECT id FROM reminder_journal
        WHERE channel='telegram' AND chat_id=? AND message_id=?""", ref).fetchone()
    if existing:
        db.execute("UPDATE reminder_journal SET delete_at=? WHERE id=?", (row["delete_at"], existing[0]))
        return existing[0]
    delivery = db.execute("""INSERT INTO reminder_journal(service_id,reminder_id,event_date,channel,
        source,status,chat_id,message_id,delete_at,attempts,next_attempt_at,finished_at)
        VALUES(?,?,?,'telegram','legacy','delete_pending',?,?,?,?,?,?)""",
        (row["service_id"], row["reminder_id"], row["event_date"], *ref, row["delete_at"],
         row["attempts"], row["next_attempt_at"], row["failed_at"])).lastrowid
    event(db, delivery, "delete_failed" if row["failed_at"] else "delete_pending", "imported")
    return delivery


def telegram_sender(registry, send, service_id, reminder_id, event_date, source, ttl, logger, *, request_id=None, planned_at=None):
    """Wrap each Telegram API call, including fallback from a closed topic."""
    from .group_send import group_message_reference

    async def tracked(chat_id, text, **kwargs):
        with registry._connection(notify=False) as db:
            delivery = enqueue(db, service_id, reminder_id, event_date, "telegram", source, ttl,
                               request_id=request_id, planned_at=planned_at)
            set_body(db, delivery, visible_telegram_text(text) if kwargs.get("parse_mode") == "HTML" else text)
        try:
            result = await send(chat_id, text, **kwargs)
        except (Exception, asyncio.CancelledError) as exc:
            with registry._connection(notify=False) as db:
                failed(db, delivery, type(exc).__name__)
            raise
        ref = group_message_reference(result, chat_id)
        try:
            with registry._connection(notify=False) as db:
                if isinstance(getattr(result, "text", None), str):
                    set_body(db, delivery, result.text)
                sent(db, delivery, chat_id, ref[1] if ref else None)
        except Exception:
            # Do not repeat an accepted send. The existing capture path can still schedule it.
            logger.exception("Не удалось записать результат Telegram в журнал напоминаний")
        return result
    return tracked


def deletion(db, delivery, status, *, reason=None, retry_at=None, now=None):
    terminal = status != "delete_retry"
    db.execute("""UPDATE reminder_journal SET attempts=attempts+1,next_attempt_at=?,finished_at=?
                  WHERE id=?""", (retry_at, stamp(now) if terminal else None, delivery))
    event(db, delivery, status, reason, now)


def telegram_result(db, expiration_id, status, **kwargs):
    row = db.execute("SELECT * FROM group_reminder_message_expirations WHERE id=?",
                     (expiration_id,)).fetchone()
    if row:
        deletion(db, attach_telegram(db, row), status, **kwargs)


async def expire_max(registry, now, logger, warn):
    from .max_api import MaxHTTPError
    client = registry.max_client
    if client is None:
        await warn_max_failures(registry, warn)
        return
    with registry._connection(notify=False) as db:
        rows = db.execute("""SELECT * FROM reminder_journal WHERE channel='max'
            AND status IN ('delete_pending','delete_retry') AND delete_at<=?
            AND (next_attempt_at IS NULL OR next_attempt_at<=?)
            ORDER BY delete_at,id LIMIT 30""", (stamp(now), stamp(now))).fetchall()
    # Sequential worker, at most two deletions per second in a chat.
    last = {}
    loop = asyncio.get_running_loop()
    for row in rows:
        chat = row["chat_id"]
        if chat in last:
            await asyncio.sleep(max(0, last[chat] + 0.51 - loop.time()))
        last[chat] = loop.time()
        status, reason, retry_at = "deleted", None, None
        try:
            if await client.delete_message(row["message_id"]) is not True:
                raise RuntimeError("MAX не подтвердил удаление")
        except Exception as exc:
            code = exc.status if isinstance(exc, MaxHTTPError) else None
            reason = f"http_{code}" if code else type(exc).__name__
            if code == 404:
                status = "missing"
            elif code in (400, 403, 405, 422) or row["attempts"] >= 9:
                status = "delete_failed"
            else:
                status = "delete_retry"
                retry_at = stamp(now + timedelta(minutes=min(60, 2 ** row["attempts"])))
            logger.warning("Удаление MAX, запись %s: %s", row["id"], reason)
        with registry._connection(notify=False) as db:
            deletion(db, row["id"], status, reason=reason, retry_at=retry_at)
            if status == "delete_failed":
                db.execute("INSERT OR IGNORE INTO max_expiry_warnings VALUES(?)", (row["id"],))
    await warn_max_failures(registry, warn)


async def warn_max_failures(registry, warn):
    with registry._connection(notify=False) as db:
        rows = db.execute("""SELECT j.id,j.reminder_id,j.event_date FROM max_expiry_warnings w
                           JOIN reminder_journal j ON j.id=w.delivery_id ORDER BY j.id LIMIT 30""").fetchall()
    for row in rows:
        if not await warn(f"Не удалось удалить напоминание MAX №{row['reminder_id']} "
                          f"за {row['event_date'] or 'дату отправки'}. Проверьте права бота и чат."):
            break
        with registry._connection(notify=False) as db:
            db.execute("DELETE FROM max_expiry_warnings WHERE delivery_id=?", (row["id"],))

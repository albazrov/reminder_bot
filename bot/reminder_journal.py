"""Delivery history for group reminders. Keep visible text for seven days, never store raw API errors."""
import asyncio
import html
import logging
import re
import sqlite3
import uuid
from contextlib import closing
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
    db.execute("""CREATE TABLE IF NOT EXISTS telegram_pending_receipts (
        delivery_id INTEGER PRIMARY KEY REFERENCES reminder_journal(id) ON DELETE CASCADE,
        chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, sent_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS max_expiry_warnings (
        delivery_id INTEGER PRIMARY KEY REFERENCES reminder_journal(id) ON DELETE CASCADE)""")
    db.execute("""CREATE TABLE IF NOT EXISTS max_pending_receipts (
        delivery_id INTEGER PRIMARY KEY REFERENCES reminder_journal(id) ON DELETE CASCADE,
        chat_id INTEGER NOT NULL, message_id TEXT, sent_at TEXT NOT NULL)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(reminder_journal)")}
    for name in ("body", "body_until", "dispatch_key", "planned_at", "edit_event_due", "edit_body_due"):
        if name not in columns:
            db.execute(f"ALTER TABLE reminder_journal ADD COLUMN {name} TEXT")
    if "receipt_pending" not in columns:
        db.execute("ALTER TABLE reminder_journal ADD COLUMN receipt_pending INTEGER NOT NULL DEFAULT 0")
    db.execute("CREATE INDEX IF NOT EXISTS journal_receipts ON reminder_journal(id) WHERE receipt_pending=1")
    db.execute("CREATE INDEX IF NOT EXISTS journal_edits_due ON reminder_journal(id) WHERE edit_event_due IS NOT NULL")
    db.execute("CREATE INDEX IF NOT EXISTS journal_body_expiry ON reminder_journal(body_until) "
               "WHERE body IS NOT NULL")
    db.execute("""CREATE TABLE IF NOT EXISTS pending_reminder_edits (
        delivery_id INTEGER PRIMARY KEY REFERENCES reminder_journal(id) ON DELETE CASCADE,
        edited_at TEXT NOT NULL, body TEXT NOT NULL)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS prune_pending_reminder_edits
        AFTER UPDATE OF body ON reminder_journal WHEN NEW.body IS NULL
        BEGIN DELETE FROM pending_reminder_edits WHERE delivery_id=NEW.id; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS prune_deferred_edit
        AFTER UPDATE OF body ON reminder_journal WHEN NEW.body IS NULL AND NEW.edit_body_due IS NOT NULL
        BEGIN UPDATE reminder_journal SET edit_body_due=NULL,edit_event_due=NULL WHERE id=NEW.id; END""")
    db.execute("""CREATE TABLE IF NOT EXISTS reminder_journal_events (
        id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL REFERENCES reminder_journal(id)
        ON DELETE CASCADE, at TEXT NOT NULL, status TEXT NOT NULL, reason TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS journal_history ON reminder_journal_events(delivery_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS journal_due ON reminder_journal(channel,status,delete_at)")
    db.execute("CREATE INDEX IF NOT EXISTS journal_dispatch ON reminder_journal(COALESCE(dispatch_key,id))")
    db.execute("CREATE INDEX IF NOT EXISTS journal_dates ON reminder_journal(queued_at)")
    db.execute("""CREATE INDEX IF NOT EXISTS journal_legacy_due
                  ON reminder_journal(delete_at,service_id) WHERE source='legacy'""")
    db.execute("""CREATE INDEX IF NOT EXISTS journal_rule_day
                  ON reminder_journal(service_id,reminder_id,event_date)""")
    # A previous release kept pending Telegram deletions, but no send timestamps.
    for row in db.execute("""SELECT x.* FROM group_reminder_message_expirations x
            WHERE NOT EXISTS (SELECT 1 FROM reminder_journal j WHERE j.channel='telegram'
            AND j.chat_id=x.chat_id AND j.message_id=CAST(x.message_id AS TEXT))""").fetchall():
        attach_telegram(db, row)


def visible_telegram_text(text):
    # The renderer escapes literal angle brackets before adding Telegram markup.
    from .reminder_links import valid_address
    from .ui import _encode_marker_value as encode

    def preserve(match):
        address, label = map(html.unescape, match.groups())
        if valid_address(address):
            return f"\x00WEB:{encode(address)}:{encode(label)}\x00"
        return match.group()

    text = re.sub(r'<a href="(https://[^"]+)">([^<]*)</a>', preserve, text, flags=re.I)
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
    with registry._connection(notify=False) as db:
        for row in db.execute("SELECT * FROM telegram_pending_receipts ORDER BY delivery_id"):
            registry.pending_telegram_receipts[row["delivery_id"]] = (
                row["chat_id"], row["message_id"], datetime.fromisoformat(row["sent_at"]),
            )
    registry.flush_max_receipts()
    deferred = reconcile_telegram(registry)
    # Only the bot that acquired the PID lock can conclude the old worker is gone.
    with registry._connection(notify=False) as db:
        rows = db.execute("SELECT id,delivery_key FROM reminder_journal "
                          "WHERE channel='telegram' AND status='queued'").fetchall()
        for row in rows:
            if row[0] not in registry.pending_telegram_receipts and row[1] not in deferred:
                failed(db, row[0], "interrupted")
        db.execute("""UPDATE max_messages SET parts_json=NULL
                      WHERE rejected=1 AND event_key LIKE 'manual:%' AND parts_json IS NOT NULL""")


def prune_bodies(registry, now):
    deferred = _replay_sends(registry, logging.getLogger(__name__), now)
    registry.flush_max_receipts()
    reconcile_telegram(registry, replay=False)
    with registry._connection(notify=False) as db:
        db.execute("UPDATE reminder_journal SET body=NULL WHERE body IS NOT NULL AND body_until<=?",
                   (stamp(now),))
        # Even if the receipt still cannot be applied, its original send time is durable.
        cutoff = stamp(now.astimezone(timezone.utc) - timedelta(days=7))
        db.executemany("UPDATE reminder_journal SET body=NULL WHERE delivery_key=? AND body IS NOT NULL",
                       ((key,) for key, sent_at in deferred.items() if sent_at <= cutoff))
        db.execute("""UPDATE reminder_journal SET body=NULL WHERE body IS NOT NULL AND id IN (
            SELECT delivery_id FROM telegram_pending_receipts WHERE sent_at<=?
            UNION ALL SELECT delivery_id FROM max_pending_receipts WHERE sent_at<=?)""",
            (cutoff, cutoff))


def event(db, delivery, status, reason=None, at=None):
    if reason and not re.fullmatch(r"[a-zA-Z0-9_]{1,48}", reason):
        reason = "unknown"
    db.execute("UPDATE reminder_journal SET status=?,reason=? WHERE id=?", (status, reason, delivery))
    db.execute("INSERT INTO reminder_journal_events(delivery_id,at,status,reason) VALUES(?,?,?,?)",
               (delivery, stamp(at), status, reason))


def enqueue(db, service_id, reminder_id, event_date, channel, source, ttl_hours, *, key=None, request_id=None, planned_at=None, queued_at=None):
    # A time change can trigger a second send for the same event. Keep retries,
    # channels and parts of one scheduled occurrence on the same report card.
    planned = stamp(planned_at) if planned_at else None
    dispatch = None
    if source == "manual" and request_id:
        dispatch = f"manual:{service_id}:{reminder_id}:{request_id}"
    elif source == "auto" and event_date:
        dispatch = f"auto:{service_id}:{reminder_id}:{event_date}"
        if planned:
            dispatch += f":{planned}"
    if key is not None:
        existing = db.execute("SELECT id,planned_at FROM reminder_journal WHERE delivery_key=?", (key,)).fetchone()
        if existing:
            if planned and not existing[1] and source == "auto":
                db.execute("UPDATE reminder_journal SET planned_at=?,dispatch_key=? "
                           "WHERE id=? AND status IN ('queued','send_retry')", (planned, dispatch, existing[0]))
            return existing[0]
    now = queued_at or datetime.now(timezone.utc)
    delivery = db.execute("""INSERT INTO reminder_journal
        (service_id,reminder_id,event_date,channel,source,ttl_hours,status,queued_at,delivery_key,dispatch_key,planned_at)
        VALUES(?,?,?,?,?,?,'queued',?,?,?,?)""",
        (service_id, reminder_id, str(event_date) if event_date else None, channel, source,
         ttl_hours, stamp(now), key, dispatch, planned)).lastrowid
    event(db, delivery, "queued", at=now)
    return delivery


def _accept(db, delivery, chat_id, message_id, sent_at):
    row = db.execute("SELECT * FROM reminder_journal WHERE id=?", (delivery,)).fetchone()
    if not row or row["sent_at"]:
        return
    mid = str(message_id) if message_id else None
    existing = mid and db.execute(
        "SELECT * FROM reminder_journal WHERE channel=? AND chat_id=? AND message_id=?",
        (row["channel"], chat_id, mid),
    ).fetchone()
    if (existing and existing["source"] == "legacy" and existing["id"] > delivery
            and existing["status"] == "delete_pending" and not existing["attempts"]
            and all(existing[k] == row[k] for k in ("service_id", "reminder_id", "event_date"))):
        # The independent expiry capture may have reached disk before our retry.
        db.execute("DELETE FROM reminder_journal WHERE id=?", (existing["id"],))
        existing = None
    if existing:
        mid = None
    ttl = row["ttl_hours"]
    now = sent_at.astimezone(timezone.utc)
    deadline = stamp(now + timedelta(hours=ttl)) if ttl and mid else None
    status = "delete_pending" if deadline else "sent"
    reason = None
    if not mid:
        status = "untracked"
        reason = "duplicate_message_id" if existing else "no_message_id"
    elif deadline and row["channel"] == "telegram":
        expiry = db.execute("""SELECT delete_at FROM group_reminder_message_expirations
                               WHERE chat_id=? AND message_id=?""", (chat_id, message_id)).fetchone()
        if expiry:
            deadline = expiry[0]
        if row["attempts"]:
            # The independent deletion worker may have finished before recovery.
            status, reason = row["status"], row["reason"]
    db.execute("""UPDATE reminder_journal SET chat_id=?,message_id=?,sent_at=?,delete_at=?,
                  body_until=?,status=?,reason=?,receipt_pending=1 WHERE id=?""",
               (chat_id, mid, stamp(now), deadline, stamp(now + timedelta(days=7)), status, reason, delivery))
    if deadline and row["channel"] == "telegram" and not row["attempts"]:
        db.execute("""INSERT OR IGNORE INTO group_reminder_message_expirations
            (service_id,reminder_id,event_date,chat_id,message_id,delete_at)
            VALUES(?,?,?,?,?,?)""", (row["service_id"], row["reminder_id"], row["event_date"],
                                     chat_id, message_id, deadline))


def _finish_receipt(db, delivery):
    row = db.execute("""SELECT sent_at,delete_at,message_id,reason FROM reminder_journal
                        WHERE id=? AND receipt_pending=1""", (delivery,)).fetchone()
    if not row:
        return
    # History may be repaired after a deletion. Never revert current status.
    events = [(delivery, row["sent_at"], "sent", None)]
    if not row["message_id"]:
        events.append((delivery, row["sent_at"], "untracked", row["reason"]))
    elif row["delete_at"]:
        events.append((delivery, row["sent_at"], "delete_pending", None))
    db.executemany("INSERT INTO reminder_journal_events(delivery_id,at,status,reason) VALUES(?,?,?,?)", events)
    db.execute("UPDATE reminder_journal SET receipt_pending=0 WHERE id=?", (delivery,))


def sent(db, delivery, chat_id, message_id, sent_at=None):
    _accept(db, delivery, chat_id, message_id, sent_at or datetime.now(timezone.utc))
    _finish_receipt(db, delivery)


def _save_telegram(registry, delivery):
    receipt = registry.pending_telegram_receipts[delivery]
    with registry._connection(notify=False) as db:
        db.execute("PRAGMA busy_timeout=0")
        _accept(db, delivery, *receipt)
        db.execute("DELETE FROM telegram_pending_receipts WHERE delivery_id=?", (delivery,))
    registry.pending_telegram_receipts.pop(delivery, None)


def flush_telegram_receipts(registry):
    logger = logging.getLogger(__name__)
    for delivery in list(registry.pending_telegram_receipts):
        try:
            _save_telegram(registry, delivery)
        except sqlite3.Error:
            logger.warning("Повтор записи подтверждения Telegram №%s отложен", delivery)


def receipt_file_path(path):
    return path.with_name(path.name + ".telegram-receipts")


def _receipt_file(registry):
    return receipt_file_path(registry.path)


def _defer_send(registry, receipt):
    # The primary database may itself be locked. Keep the independent spool
    # private and store only recovery data, never the API response or token.
    path = _receipt_file(registry)
    registry._ensure_private_database_file(path)
    with closing(sqlite3.connect(path, timeout=1)) as spool, spool:
        spool.execute("""CREATE TABLE IF NOT EXISTS receipts (
            key TEXT PRIMARY KEY, service TEXT, reminder INTEGER, day TEXT, source TEXT,
            ttl INTEGER, request TEXT, planned TEXT, chat INTEGER, mid INTEGER,
            queued TEXT, sent TEXT, body TEXT, edited TEXT)""")
        spool.execute("INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)", receipt)


def update_deferred_send(registry, key, text, now):
    path = _receipt_file(registry)
    if not path.exists():
        return
    registry._ensure_private_database_file(path)
    with closing(sqlite3.connect(path, timeout=1)) as spool, spool:
        spool.execute("""UPDATE receipts SET body=?,edited=? WHERE chat=? AND mid=?
                         AND body IS NOT NULL AND sent>?""",
                      (visible_telegram_text(text), stamp(now), *key, stamp(now - timedelta(days=7))))


def _replay_sends(registry, logger, now=None):
    deferred = {}
    try:
        path = _receipt_file(registry)
        if not path.exists():
            return deferred
        registry._ensure_private_database_file(path)
        with closing(sqlite3.connect(path, timeout=0)) as spool:
            spool.row_factory = sqlite3.Row
            with spool:
                spool.execute("UPDATE receipts SET body=NULL WHERE sent<=? AND body IS NOT NULL",
                              (stamp((now or datetime.now(timezone.utc)) - timedelta(days=7)),))
            rows = spool.execute("SELECT * FROM receipts ORDER BY rowid").fetchall()
            deferred.update((row["key"], row["sent"]) for row in rows)
            for row in rows:
                try:
                    with registry._connection(notify=False) as db:
                        db.execute("PRAGMA busy_timeout=0")
                        _restore_send(db, row)
                    # A crash between commits is safe: the delivery key is unique.
                    with spool:
                        spool.execute("DELETE FROM receipts WHERE key=?", (row["key"],))
                except sqlite3.Error as exc:
                    logger.warning("Восстановление квитанции отправки Telegram отложено")
                    # Python < 3.11 does not expose SQLite result codes.
                    code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                    if code in (5, 6) or str(exc).lower().startswith((
                        "database is locked", "database is busy", "database table is locked",
                        "database schema is locked",
                    )):
                        break
    except (OSError, sqlite3.Error):
        logger.warning("Не удалось прочитать резервные квитанции Telegram")
    return deferred


def record_edit_once(db, delivery, at):
    return db.execute("""INSERT INTO reminder_journal_events(delivery_id,at,status)
        SELECT ?,?,'edited' WHERE NOT EXISTS (
            SELECT 1 FROM reminder_journal_events
            WHERE delivery_id=? AND status='edited' AND at=?)""",
        (delivery, at, delivery, at)).rowcount


def _restore_send(db, row):
    existing = db.execute("SELECT id,sent_at,reason FROM reminder_journal WHERE delivery_key=?",
                          (row["key"],)).fetchone()
    if existing and existing["sent_at"]:
        # A flush from memory confirms only the send. The edit may still be
        # exclusive to the spool. Replay it once, without rolling back a later edit.
        if not row["edited"]:
            return
        edit = (existing["id"], row["edited"])
        added = record_edit_once(db, *edit)
        # Consume an identical fallback only in the transaction that records
        # its event. A later queued edit can otherwise discard that history.
        if added and row["body"] is not None:
            db.execute("""UPDATE reminder_journal SET edit_event_due=NULL,edit_body_due=NULL
                          WHERE id=? AND edit_event_due=? AND COALESCE(edit_body_due,body)=?""",
                       (*edit, row["body"]))
            # The fallback commits the new body before it can record its event.
            # For equal second-resolution stamps prefer the primary database.
            db.execute("""UPDATE reminder_journal SET body=?
                WHERE id=? AND body IS NOT NULL AND body_until>?
                AND (edit_event_due IS NULL OR edit_event_due<?) AND NOT EXISTS (
                    SELECT 1 FROM reminder_journal_events
                    WHERE delivery_id=? AND status='edited' AND at>?)""",
                (row["body"], existing["id"], stamp(), row["edited"], *edit))
        return
    if existing and existing["reason"] == "interrupted":
        # The spool itself may have been unavailable during startup.
        db.execute("DELETE FROM reminder_journal_events WHERE delivery_id=? "
                   "AND status='send_failed' AND reason='interrupted'", (existing["id"],))
        db.execute("UPDATE reminder_journal SET status='queued',reason=NULL WHERE id=?", (existing["id"],))
    planned = datetime.fromisoformat(row["planned"]) if row["planned"] else None
    delivery = enqueue(db, row["service"], row["reminder"], row["day"], "telegram",
                       row["source"], row["ttl"], key=row["key"], request_id=row["request"],
                       planned_at=planned, queued_at=datetime.fromisoformat(row["queued"]))
    previous = db.execute("""SELECT id FROM reminder_journal WHERE channel='telegram'
        AND chat_id=? AND message_id=? AND source='legacy' AND service_id=? AND reminder_id=?""",
        (row["chat"], str(row["mid"]), row["service"], row["reminder"])).fetchone()
    if previous:
        # The independent TTL worker may already have deleted the message.
        # Enrich its original row, preserving attempts, history and status.
        original = previous[0]
        dispatch = db.execute("SELECT dispatch_key FROM reminder_journal WHERE id=?", (delivery,)).fetchone()[0]
        db.execute("UPDATE reminder_journal_events SET delivery_id=? WHERE delivery_id=?", (original, delivery))
        db.execute("DELETE FROM reminder_journal WHERE id=?", (delivery,))
        until = stamp(datetime.fromisoformat(row["sent"]) + timedelta(days=7))
        db.execute("""UPDATE reminder_journal SET source=?,ttl_hours=?,queued_at=?,planned_at=?,
            dispatch_key=?,delivery_key=?,sent_at=?,body_until=?,body=? WHERE id=?""",
            (row["source"], row["ttl"], row["queued"], row["planned"], dispatch, row["key"],
             row["sent"], until, row["body"], original))
        db.execute("INSERT INTO reminder_journal_events(delivery_id,at,status) VALUES(?,?,'sent')",
                   (original, row["sent"]))
    else:
        original = delivery
        set_body(db, delivery, row["body"])
        sent(db, delivery, row["chat"], row["mid"], datetime.fromisoformat(row["sent"]))
    if row["edited"]:
        db.execute("INSERT INTO reminder_journal_events(delivery_id,at,status) VALUES(?,?,'edited')",
                   (original, row["edited"]))


def reconcile_telegram(registry, *, replay=True):
    logger = logging.getLogger(__name__)
    deferred = set(_replay_sends(registry, logger)) if replay else set()
    flush_telegram_receipts(registry)
    for delivery, (reason, at) in list(registry.pending_telegram_failures.items()):
        try:
            with registry._connection(notify=False) as db:
                failed(db, delivery, reason, at=at)
            registry.pending_telegram_failures.pop(delivery, None)
        except sqlite3.Error:
            logger.warning("Повтор записи ошибки Telegram №%s отложен", delivery)
    with registry._connection(notify=False) as db:
        rows = db.execute("SELECT id FROM reminder_journal WHERE receipt_pending=1").fetchall()
    for row in rows:
        try:
            with registry._connection(notify=False) as db:
                _finish_receipt(db, row[0])
        except sqlite3.Error:
            logger.warning("Повтор записи истории напоминания №%s отложен", row[0])
    return deferred


def failed(db, delivery, reason, *, retry=False, at=None):
    row = db.execute("SELECT sent_at FROM reminder_journal WHERE id=?", (delivery,)).fetchone()
    if row and not row[0]:
        if not retry:
            db.execute("UPDATE reminder_journal SET body_until=? WHERE id=? AND body IS NOT NULL",
                       (stamp((at or datetime.now(timezone.utc)) + timedelta(days=7)), delivery))
        event(db, delivery, "send_retry" if retry else "send_failed", reason, at)


def attach_telegram(db, row):
    ref = (row["chat_id"], str(row["message_id"]))
    existing = db.execute("""SELECT id FROM reminder_journal
        WHERE channel='telegram' AND chat_id=? AND message_id=?""", ref).fetchone()
    if existing:
        db.execute("UPDATE reminder_journal SET delete_at=? WHERE id=?", (row["delete_at"], existing[0]))
        return existing[0]
    captured = db.execute("""SELECT delivery_id FROM telegram_pending_receipts
                             WHERE chat_id=? AND message_id=? ORDER BY delivery_id LIMIT 1""", ref).fetchone()
    if captured:
        return captured[0]
    delivery = db.execute("""INSERT INTO reminder_journal(service_id,reminder_id,event_date,channel,
        source,status,chat_id,message_id,delete_at,attempts,next_attempt_at,finished_at)
        VALUES(?,?,?,'telegram','legacy','delete_pending',?,?,?,?,?,?)""",
        (row["service_id"], row["reminder_id"], row["event_date"], *ref, row["delete_at"],
         row["attempts"], row["next_attempt_at"], row["failed_at"])).lastrowid
    event(db, delivery, "delete_failed" if row["failed_at"] else "delete_pending", "imported")
    return delivery


def telegram_sender(registry, send, service_id, reminder_id, event_date, source, ttl, logger, *, request_id=None, planned_at=None):
    """Track one dispatch, including retries in the group's general topic."""
    from aiogram.exceptions import TelegramAPIError

    from .group_send import group_message_reference

    topic_failure = None

    def prepare(chat_id, text, kwargs, key):
        nonlocal topic_failure
        with registry._connection(notify=False) as db:
            if topic_failure and not kwargs.get("message_thread_id") and topic_failure[:2] == (chat_id, text):
                # Only send_to_service_group decides whether to retry. Keep an
                # unretried failure terminal and a retry recoverable on restart.
                delivery = topic_failure[2]
                recorded = db.execute("""UPDATE reminder_journal_events SET status='send_retry'
                              WHERE delivery_id=? AND status='send_failed'""", (delivery,))
                if not recorded.rowcount:
                    event(db, delivery, "send_retry", topic_failure[3])
                db.execute("""UPDATE reminder_journal SET status='queued',reason=NULL,body_until=NULL
                              WHERE id=?""", (delivery,))
            else:
                delivery = enqueue(db, service_id, reminder_id, event_date, "telegram", source, ttl,
                                   key=key, request_id=request_id, planned_at=planned_at)
                set_body(db, delivery, visible_telegram_text(text) if kwargs.get("parse_mode") == "HTML" else text)
        registry.pending_telegram_failures.pop(delivery, None)
        topic_failure = None
        return delivery

    async def tracked(chat_id, text, **kwargs):
        nonlocal topic_failure
        queued = stamp()
        # A receipt can outlive the process, including when SQLite became
        # unavailable between enqueue and the Telegram response.
        key = (topic_failure[4] if topic_failure and not kwargs.get("message_thread_id")
               and topic_failure[:2] == (chat_id, text) else "telegram:" + uuid.uuid4().hex)
        try:
            delivery = prepare(chat_id, text, kwargs, key)
        except sqlite3.Error:
            # Never include the API call in a database retry.
            logger.warning("Журнал недоступен перед отправкой Telegram")
            delivery = None
        try:
            result = await send(chat_id, text, **kwargs)
        except (Exception, asyncio.CancelledError) as exc:
            if delivery is not None:
                try:
                    with registry._connection(notify=False) as db:
                        failed(db, delivery, type(exc).__name__)
                except sqlite3.Error:
                    registry.pending_telegram_failures[delivery] = (type(exc).__name__, datetime.now(timezone.utc))
                    logger.warning("Не удалось записать ошибку отправки Telegram №%s", delivery)
                if kwargs.get("message_thread_id") and isinstance(exc, TelegramAPIError):
                    topic_failure = (chat_id, text, delivery, type(exc).__name__, key)
            raise
        accepted = datetime.now(timezone.utc)
        tracked.accepted_at = accepted
        ref = group_message_reference(result, chat_id)

        def defer():
            try:
                _defer_send(registry, (
                    key, service_id, reminder_id, str(event_date) if event_date else None,
                    source, ttl, request_id, stamp(planned_at) if planned_at else None,
                    chat_id, ref[1] if ref else None, queued, stamp(accepted),
                    visible_telegram_text(text) if kwargs.get("parse_mode") == "HTML" else text,
                ))
            except (OSError, sqlite3.Error):
                logger.error("Telegram принял сообщение, но оба хранилища квитанций недоступны")

        if delivery is None:
            try:
                delivery = prepare(chat_id, text, kwargs, key)
            except sqlite3.Error:
                defer()
                return result
        registry.pending_telegram_receipts[delivery] = (
            chat_id, ref[1] if ref else None, accepted,
        )
        try:
            # Commit the reference, deadline and expiry job before appending history.
            # Only receipt metadata is retained in memory while SQLite is unavailable.
            try:
                _save_telegram(registry, delivery)
            except sqlite3.Error:
                _save_telegram(registry, delivery)
            with registry._connection(notify=False) as db:
                _finish_receipt(db, delivery)
        except Exception:
            # A manual send without expiry has no later deletion capture.
            if delivery in registry.pending_telegram_receipts:
                captured = False
                try:
                    if ref:
                        with registry._connection(notify=False) as db:
                            db.execute("PRAGMA busy_timeout=0")
                            registry._capture_telegram_receipts(db, ((chat_id, ref[1]),))
                            # Capture deliberately tolerates individual INSERT failures.
                            captured = db.execute("SELECT 1 FROM telegram_pending_receipts WHERE delivery_id=?",
                                                  (delivery,)).fetchone() is not None
                except sqlite3.Error:
                    captured = False
                if not captured:
                    defer()
            logger.warning("Запись подтверждения Telegram №%s будет повторена без отправки", delivery)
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
        try:
            with registry._connection(notify=False) as db:
                deletion(db, row["id"], status, reason=reason, retry_at=retry_at)
                if status == "delete_failed":
                    db.execute("INSERT OR IGNORE INTO max_expiry_warnings VALUES(?)", (row["id"],))
        except sqlite3.Error:
            logger.exception("Не удалось сохранить результат удаления MAX №%s", row["id"])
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

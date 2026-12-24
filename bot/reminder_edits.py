"""Refresh known Telegram reminders after a replacement without sending a second copy."""
from __future__ import annotations

import hashlib
import html
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import LinkPreviewOptions

from .reminder_journal import (
    _replay_sends, edited_telegram, record_edit_once, stamp, update_deferred_send, visible_telegram_text,
)
from .group_send import group_message_reference
from .notifier import TELEGRAM_TEXT_LIMIT
from .ui import render_edit_screen, render_screen_chunks


def _edit_text(text, day):
    # A partial roster could look authoritative while omitting the replacement.
    chunks = render_screen_chunks(text, limit=TELEGRAM_TEXT_LIMIT)
    if len(chunks) == 1:
        return chunks[0]
    return render_edit_screen(
        f"⚠️ График на {day:%d.%m.%Y} изменился.\n"
        "Обновлённое напоминание не помещается в одно сообщение. "
        "Проверьте назначения в графике бота.",
        limit=TELEGRAM_TEXT_LIMIT,
    )


def delivery_route(registry, service):
    # Take the watermark before awaiting Telegram so in-flight changes are retried.
    with registry._connection(notify=False) as db:
        row = db.execute(
            "SELECT next_value FROM runtime_counters WHERE name='replacement_revision'"
        ).fetchone()
        revision = row[0] if row else 0
    return dict(service, checked_revision=revision)


def capture(refs, route, message, chat_id, thread_id):
    reference = group_message_reference(message, chat_id)
    if reference is not None:
        refs.append(reference)
        route["delivery_thread_id"] = thread_id


def _fingerprint(registry, service, reminder):
    # Never re-purpose an existing message for another topic, template or rule.
    fields = ("id", "task", "task_day", "reminder_days", "active_from", "active_until", "reminder_time")
    data = [service.get("group_thread_id"), registry.resolve_group_text(reminder, service),
            *(reminder.get(key) for key in fields)]
    return hashlib.sha256(json.dumps(data, default=str).encode()).hexdigest()


def remember(registry, service, reminder, refs, event_date, source_sunday, sent_day,
             ttl_hours, started_at, logger, assignment_state=None, *, assignment_weeks=None, delivered_at=None):
    if len(refs) != 1 or not event_date:
        return
    chat, message = refs[0]
    if chat != service.get("group_chat_id"):
        return
    try:
        # A closed topic stays configured. Only a deleted topic is reset by
        # send_to_service_group. Never adopt a different newly configured topic.
        if service.get("group_thread_id") and service.get("delivery_thread_id") is None:
            current = registry.get_service(service["id"])
            if current and current.get("group_thread_id") is None:
                service = dict(service, group_thread_id=None)
        until = started_at + timedelta(hours=ttl_hours) if ttl_hours else None
        with registry._connection(notify=False) as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO reminder_edit_targets "
                "(service_id,reminder_id,chat_id,message_id,event_date,source_sunday,sent_day,"
                "expires_at,fingerprint,checked_at,checked_revision,assignment_weeks,delivered_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (service["id"], reminder["id"], chat, message, str(event_date),
                 str(source_sunday) if source_sunday else None, str(sent_day),
                 until.isoformat() if until else None, _fingerprint(registry, service, reminder),
                 started_at.isoformat(), service.get("checked_revision", 0),
                 json.dumps([sorted(assignment_weeks), service.get("checked_revision", 0)]) if assignment_weeks else None,
                 stamp(delivered_at or started_at)),
            )
            if inserted.rowcount and assignment_state:
                _save_sources(db, (chat, message), assignment_state)
    except Exception:
        logger.exception("Не удалось сохранить ссылку для обновления напоминания")


def _save_sources(db, key, state):
    db.execute("DELETE FROM reminder_edit_sources WHERE chat_id=? AND message_id=?", key)
    if state:
        sunday, _, states = state
        db.executemany(
            "INSERT OR IGNORE INTO reminder_edit_sources VALUES (?,?,?,?)",
            [(*key, field[0], sunday) for field, *_ in states],
        )


def _current(registry, row):
    service = registry.get_service(row["service_id"])
    reminder = registry.get_group_reminder(row["reminder_id"])
    return (service and service["enabled"] and service.get("group_chat_id") == row["chat_id"]
            and reminder and reminder["enabled"] and reminder["service_id"] == row["service_id"]
            and row["fingerprint"] == _fingerprint(registry, service, reminder)
            and (not row["expires_at"] or datetime.now(timezone.utc).isoformat() < row["expires_at"]))


def _queue_journal_edit(db, key, edited, now):
    # Keep only the latest confirmed text. The delivery owns its retention
    # deadline, even when the edit target has expired or the bot restarts.
    values = (stamp(now), visible_telegram_text(edited), *key)
    saved = db.execute("""INSERT OR REPLACE INTO pending_reminder_edits(delivery_id,edited_at,body)
        SELECT id,?,? FROM reminder_journal WHERE channel='telegram' AND chat_id=? AND message_id=?
        AND body IS NOT NULL AND body_until>?""",
        (*values, stamp(now)))
    if not saved.rowcount:
        # Telegram may already have accepted the send while _accept is still pending.
        db.execute("""INSERT OR REPLACE INTO pending_reminder_edits(delivery_id,edited_at,body)
            SELECT r.delivery_id,?,? FROM telegram_pending_receipts r
            JOIN reminder_journal j ON j.id=r.delivery_id
            WHERE r.chat_id=? AND r.message_id=? AND r.sent_at>?
            AND j.body IS NOT NULL AND j.sent_at IS NULL ORDER BY r.delivery_id LIMIT 1""",
            (*values, stamp(now - timedelta(days=7))))
    # A newer queued edit supersedes an older fallback for this delivery.
    db.execute("""UPDATE reminder_journal SET edit_body_due=NULL,edit_event_due=NULL
        WHERE edit_body_due IS NOT NULL AND id IN (
            SELECT delivery_id FROM pending_reminder_edits WHERE edited_at=?)
        AND ((chat_id=? AND message_id=?) OR id IN (
            SELECT delivery_id FROM telegram_pending_receipts WHERE chat_id=? AND message_id=?))""",
        (stamp(now), *key, *key))


def _save_edit_without_queue(db, key, edited, now):
    # The target can expire before a retry. Preserve the confirmed body on
    # its original delivery and append the event independently of the edit.
    text, at = visible_telegram_text(edited), stamp(now)
    # A retry from memory may follow successful recovery from the receipt.
    db.execute("""UPDATE reminder_journal SET edit_body_due=?,edit_event_due=?
        WHERE body IS NOT NULL AND channel='telegram'
        AND (body IS NOT ? OR NOT EXISTS (
            SELECT 1 FROM reminder_journal_events e WHERE e.delivery_id=reminder_journal.id
            AND e.status='edited' AND e.at=?)) AND (
            (chat_id=? AND message_id=? AND body_until>?) OR
            id IN (SELECT delivery_id FROM telegram_pending_receipts
                   WHERE chat_id=? AND message_id=? AND sent_at>?))""",
        (text, at, text, at, *key, at, *key, stamp(now - timedelta(days=7))))
    db.execute("""DELETE FROM pending_reminder_edits WHERE delivery_id IN
        (SELECT id FROM reminder_journal WHERE channel='telegram' AND chat_id=? AND message_id=?
         UNION ALL SELECT delivery_id FROM telegram_pending_receipts WHERE chat_id=? AND message_id=?)""",
        (*key, *key))


def _reconcile_journal_edits(registry, logger):
    # Persist the new body independently of the event log. A trigger on a
    # single delivery must not prevent other deliveries from recovering.
    try:
        with registry._connection(notify=False) as db:
            due = db.execute("SELECT id FROM reminder_journal WHERE edit_event_due IS NOT NULL").fetchall()
        for (delivery,) in due:
            try:
                with registry._connection(notify=False) as db:
                    # The receipt spool may already have restored a later edit.
                    db.execute("""UPDATE reminder_journal SET body=CASE WHEN EXISTS (
                            SELECT 1 FROM reminder_journal_events e WHERE e.delivery_id=reminder_journal.id
                            AND e.status='edited' AND e.at>reminder_journal.edit_event_due
                        ) THEN body ELSE edit_body_due END,edit_body_due=NULL
                        WHERE id=? AND edit_body_due IS NOT NULL AND body IS NOT NULL
                        AND (body_until>? OR id IN (SELECT delivery_id FROM telegram_pending_receipts
                        WHERE sent_at>?))""", (delivery, stamp(), stamp(datetime.now(timezone.utc) - timedelta(days=7))))
                with registry._connection(notify=False) as db:
                    db.execute("""INSERT INTO reminder_journal_events(delivery_id,at,status)
                        SELECT id,edit_event_due,'edited' FROM reminder_journal
                        WHERE id=? AND edit_event_due IS NOT NULL AND edit_body_due IS NULL""", (delivery,))
                    db.execute("UPDATE reminder_journal SET edit_event_due=NULL WHERE id=? AND edit_body_due IS NULL",
                               (delivery,))
            except sqlite3.Error as exc:
                logger.warning("Повтор записи правки отложен (%s)", type(exc).__name__)
    except sqlite3.Error as exc:
        logger.warning("Не удалось проверить отложенные правки (%s)", type(exc).__name__)

    try:
        with registry._connection(notify=False) as db:
            # Until the receipt is accepted, the journal has no Telegram message reference.
            pending = db.execute("""SELECT p.delivery_id FROM pending_reminder_edits p
                LEFT JOIN telegram_pending_receipts r ON r.delivery_id=p.delivery_id
                WHERE r.delivery_id IS NULL OR r.sent_at<=?""",
                (stamp(datetime.now(timezone.utc) - timedelta(days=7)),)).fetchall()
    except sqlite3.Error as exc:
        logger.warning("Не удалось проверить очередь правок напоминаний (%s)", type(exc).__name__)
        return
    for (delivery,) in pending:
        try:
            with registry._connection(notify=False) as db:
                # Apply and dequeue in one transaction. Recheck expiry before replaying the edit.
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("""SELECT j.chat_id,j.message_id,p.edited_at,p.body
                    FROM pending_reminder_edits p JOIN reminder_journal j ON j.id=p.delivery_id
                    WHERE p.delivery_id=? AND j.body IS NOT NULL AND j.body_until>?""",
                    (delivery, stamp())).fetchone()
                if row and db.execute("""SELECT 1 FROM reminder_journal_events
                        WHERE delivery_id=? AND status='edited' AND at>?""",
                        (delivery, row["edited_at"])).fetchone():
                    record_edit_once(db, delivery, row["edited_at"])
                elif row:
                    edited_telegram(db, (row["chat_id"], row["message_id"]),
                                    html.escape(row["body"]), datetime.fromisoformat(row["edited_at"]))
                db.execute("DELETE FROM pending_reminder_edits WHERE delivery_id=?", (delivery,))
        except Exception as exc:
            logger.warning("Не удалось записать правку доставки %s в журнал (%s)", delivery, type(exc).__name__)


def _flush_confirmed_edits(registry, now, logger):
    # Last resort when neither durable write worked. The original delivery,
    # not the lifetime of the editable message, determines retention.
    for key, (text, edited_at, deadline, revision, weeks, sources) in list(registry.pending_telegram_edits.items()):
        if now >= deadline:
            text = None
            registry.pending_telegram_edits[key] = (None, edited_at, deadline, revision, weeks, sources)
        _commit_edit(registry, key, text, edited_at, revision, weeks, sources, logger)


def _commit_edit(registry, key, text, edited_at, revision, weeks, sources, logger):
    deferred_failed = False
    if text is not None:
        try:
            update_deferred_send(registry, key, text, edited_at)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Не удалось обновить резервную квитанцию (%s)", type(exc).__name__)
            deferred_failed = True
            _replay_sends(registry, logger)
    # Acknowledge the revision only with a durable journal edit.
    for save in (_queue_journal_edit, _save_edit_without_queue):
        try:
            with registry._connection(notify=False) as db:
                if deferred_failed and not db.execute("""SELECT 1 FROM reminder_journal
                        WHERE channel='telegram' AND chat_id=? AND message_id=? AND sent_at IS NOT NULL
                        UNION ALL SELECT 1 FROM telegram_pending_receipts
                        WHERE chat_id=? AND message_id=? LIMIT 1""", (*key, *key)).fetchone():
                    # No reliable retention deadline. Retry from the target revision.
                    return None
                if text is not None:
                    save(db, key, text, edited_at)
                updated = db.execute("""UPDATE reminder_edit_targets SET checked_revision=?,
                    retry_after='',assignment_weeks=?,checked_at=?
                    WHERE chat_id=? AND message_id=? AND checked_revision<?""",
                    (revision, weeks, edited_at.isoformat(), *key, revision))
                if updated.rowcount and sources is not None:
                    _save_sources(db, key, sources)
            registry.pending_telegram_edits.pop(key, None)
            return True
        except sqlite3.Error as exc:
            logger.warning("Не удалось сохранить правку напоминания (%s)", type(exc).__name__)
    return None if deferred_failed else False


async def refresh(bot, registry, preview, today, logger):
    now = datetime.now(timezone.utc)
    _flush_confirmed_edits(registry, now, logger)
    with registry._connection(notify=False) as db:
        db.execute("DELETE FROM reminder_edit_targets WHERE expires_at<=? OR event_date<?",
                   (now.isoformat(), (today - timedelta(days=6)).isoformat()))
        rows = db.execute(
            """WITH changes AS (
               SELECT t.chat_id,t.message_id,MAX(r.revision,r.approval_revision) AS revision
               FROM reminder_edit_targets t
               JOIN service_replacements r ON MAX(r.revision,r.approval_revision)>t.checked_revision
                AND ((r.service_id=t.service_id
                      AND (r.event_date=t.event_date OR r.source_sunday=t.event_date))
                     OR EXISTS (SELECT 1 FROM reminder_edit_sources s
                                WHERE s.chat_id=t.chat_id AND s.message_id=t.message_id
                                AND s.service_id=r.service_id
                                AND s.sunday=COALESCE(r.source_sunday,r.event_date)))
               UNION ALL
               SELECT t.chat_id,t.message_id,p.reminder_revision
               FROM reminder_edit_targets t
               JOIN schedule_plans p ON p.reminder_revision>t.checked_revision
                AND p.reminder_revision>0 AND p.approved_json IS NOT NULL
                AND ((p.service_id=t.service_id AND p.month IN (
                         strftime('%Y-%m', t.event_date, 'weekday 0'),
                         strftime('%Y-%m', t.event_date, '-6 days', 'weekday 0')))
                     OR EXISTS (SELECT 1 FROM reminder_edit_sources s
                                WHERE s.chat_id=t.chat_id AND s.message_id=t.message_id
                                AND s.service_id=p.service_id AND substr(s.sunday,1,7)=p.month))
               )
               SELECT t.*, MAX(c.revision) AS revision,
                 COALESCE((SELECT body_until FROM reminder_journal j WHERE j.channel='telegram'
                           AND j.chat_id=t.chat_id AND j.message_id=t.message_id),
                          (SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00',r.sent_at,'+7 days')
                           FROM telegram_pending_receipts r WHERE r.chat_id=t.chat_id
                           AND r.message_id=t.message_id)) AS retention_end
               FROM reminder_edit_targets t JOIN changes c USING (chat_id,message_id)
               WHERE t.retry_after<=?
               GROUP BY t.chat_id,t.message_id ORDER BY t.retry_after,t.checked_revision LIMIT 20""",
            (now.isoformat(),),
        ).fetchall()
    for row in rows:
        key = row["chat_id"], row["message_id"]
        confirmed = registry.pending_telegram_edits.get(key)
        if confirmed and confirmed[3] >= row["revision"]:
            # The journal retry is independent of the Telegram edit.
            continue
        remove = False
        edited = None
        sources = None
        weeks = row["assignment_weeks"]
        try:
            if not _current(registry, row):
                remove = True
            else:
                day = date.fromisoformat(row["event_date"])
                source = date.fromisoformat(row["source_sunday"]) if row["source_sunday"] else None
                occurrence = (day, date.fromisoformat(row["sent_day"]), source)
                context = {"saved_weeks": json.loads(weeks)} if weeks else {}
                result = await preview(row["reminder_id"], occurrence, **context)
                withdrawn = result.get("assignment_removed", False)
                if (not result.get("has_data") and not withdrawn) or result.get("event_date") != row["event_date"]:
                    raise ValueError("Нет подтверждённых данных для обновления")
                if not _current(registry, row):
                    remove = True
                else:
                    if not withdrawn:
                        sources = result.get("assignment_state")
                        if "assignment_weeks" in result:
                            updated = result["assignment_weeks"]
                            weeks = json.dumps([updated, row["revision"]]) if updated else None
                    edited = _edit_text(result["text"], day)
                    await bot.edit_message_text(
                        chat_id=key[0], message_id=key[1], text=edited,
                        parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning("Telegram не разрешил обновить напоминание %s", row["reminder_id"])
                remove = True
        except Exception as exc:
            logger.warning("Повтор обновления напоминания %s (%s)", row["reminder_id"], type(exc).__name__)
            with registry._connection(notify=False) as db:
                db.execute("UPDATE reminder_edit_targets SET retry_after=? WHERE chat_id=? AND message_id=?",
                           ((now + timedelta(minutes=5)).isoformat(), *key))
            continue
        if remove:
            with registry._connection(notify=False) as db:
                db.execute("DELETE FROM reminder_edit_targets WHERE chat_id=? AND message_id=?", key)
            continue
        saved = _commit_edit(registry, key, edited, now, row["revision"], weeks, sources, logger)
        if not saved:
            deadline = datetime.fromisoformat(row["retention_end"]) if row["retention_end"] else now
            if not row["retention_end"] and row["delivered_at"]:
                deadline = datetime.fromisoformat(row["delivered_at"]) + timedelta(days=7)
            if saved is False or deadline > now:
                registry.pending_telegram_edits[key] = (
                    edited if deadline > now else None, now, deadline, row["revision"], weeks, sources,
                )
            try:
                with registry._connection(notify=False) as db:
                    db.execute("UPDATE reminder_edit_targets SET retry_after=? "
                               "WHERE chat_id=? AND message_id=?",
                               ((now + timedelta(minutes=5)).isoformat(), *key))
            except sqlite3.Error:
                logger.warning("Повтор записи правки отложен до следующего прохода")
    _reconcile_journal_edits(registry, logger)

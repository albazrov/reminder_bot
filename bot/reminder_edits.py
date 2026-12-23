"""Refresh known Telegram reminders after a replacement without sending a second copy."""
from __future__ import annotations

import hashlib
import html
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import LinkPreviewOptions

from .reminder_journal import edited_telegram, stamp, visible_telegram_text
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
             ttl_hours, started_at, logger, assignment_state=None, *, assignment_weeks=None):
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
                "expires_at,fingerprint,checked_at,checked_revision,assignment_weeks) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (service["id"], reminder["id"], chat, message, str(event_date),
                 str(source_sunday) if source_sunday else None, str(sent_day),
                 until.isoformat() if until else None, _fingerprint(registry, service, reminder),
                 started_at.isoformat(), service.get("checked_revision", 0),
                 json.dumps([sorted(assignment_weeks), service.get("checked_revision", 0)]) if assignment_weeks else None),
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


def _reconcile_journal_edits(registry, logger):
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
                if row:
                    edited_telegram(db, (row["chat_id"], row["message_id"]),
                                    html.escape(row["body"]), datetime.fromisoformat(row["edited_at"]))
                db.execute("DELETE FROM pending_reminder_edits WHERE delivery_id=?", (delivery,))
        except Exception as exc:
            logger.warning("Не удалось записать правку доставки %s в журнал (%s)", delivery, type(exc).__name__)


async def refresh(bot, registry, preview, today, logger):
    now = datetime.now(timezone.utc)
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
               SELECT t.*, MAX(c.revision) AS revision
               FROM reminder_edit_targets t JOIN changes c USING (chat_id,message_id)
               WHERE t.retry_after<=?
               GROUP BY t.chat_id,t.message_id ORDER BY t.retry_after,t.checked_revision LIMIT 20""",
            (now.isoformat(),),
        ).fetchall()
    for row in rows:
        key = row["chat_id"], row["message_id"]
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
        journal_fallback = False
        with registry._connection(notify=False) as db:
            if remove:
                db.execute("DELETE FROM reminder_edit_targets WHERE chat_id=? AND message_id=?", key)
            else:
                # A withdrawal is an edit too. Keep tracking the message until
                # expiry so a later reapproval can restore the same assignment.
                if edited is not None:
                    try:
                        _queue_journal_edit(db, key, edited, now)
                    except sqlite3.Error as exc:
                        # Even RAISE(ROLLBACK) must leave the following revision update independent.
                        journal_fallback = True
                        logger.warning("Не удалось поставить правку в очередь журнала (%s)", type(exc).__name__)
                db.execute("UPDATE reminder_edit_targets SET checked_revision=MAX(checked_revision,?),"
                           "checked_at=?,assignment_weeks=?,retry_after='' WHERE chat_id=? AND message_id=?",
                           (row["revision"], now.isoformat(), weeks, *key))
                if sources is not None:
                    _save_sources(db, key, sources)
        if journal_fallback:
            # A journal rollback must not undo the confirmed Telegram revision.
            try:
                with registry._connection(notify=False) as db:
                    if db.execute("SELECT 1 FROM telegram_pending_receipts WHERE chat_id=? AND message_id=?",
                                  key).fetchone():
                        _queue_journal_edit(db, key, edited, now)
                        continue
                    edited_telegram(db, key, edited, now)
                    db.execute("""DELETE FROM pending_reminder_edits WHERE delivery_id IN
                        (SELECT id FROM reminder_journal WHERE channel='telegram' AND chat_id=? AND message_id=?)""",
                        key)
            except Exception as exc:
                logger.warning("Не удалось записать правку напоминания %s в журнал (%s)",
                               row["reminder_id"], type(exc).__name__)
    _reconcile_journal_edits(registry, logger)

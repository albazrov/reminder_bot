"""Read historical group delivery marks without changing the message journal."""
import re
from datetime import datetime, timedelta


def _moment(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.utcoffset() is not None else None


def legacy_receipts(db, delivery_id):
    """Return marks for a rule and date, never acceptance times for a message."""
    # Old deletion jobs had no dispatch ID. Two parts, a manual send or a
    # later dispatch for this date make a match to one card ambiguous.
    row = db.execute("""
        SELECT j.reminder_id,j.event_date,j.chat_id,j.delete_at,e.at
        FROM reminder_journal j
        JOIN group_reminders r ON r.id=j.reminder_id AND r.service_id=j.service_id
        JOIN reminder_journal_events e ON e.delivery_id=j.id AND e.reason='imported'
        WHERE j.id=? AND j.source='legacy' AND j.channel='telegram'
          AND j.sent_at IS NULL AND j.chat_id<0 AND j.message_id IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM reminder_journal other
              WHERE other.service_id=j.service_id AND other.reminder_id=j.reminder_id
                AND other.event_date=j.event_date AND other.id<>j.id
          )
        """, (delivery_id,)).fetchone()
    if not row:
        return {}
    reminder, day, chat, deadline, imported = row
    imported = _moment(imported)
    if imported is None:
        return {}

    marks = dict(db.execute("""
        SELECT recipient_key,delivered_at FROM group_reminder_deliveries
        WHERE reminder_id=? AND event_date=?
          AND (recipient_key GLOB 'group:*' OR recipient_key GLOB 'max:*')
        """, (reminder, day)))
    group = f"group:{chat}"
    if any(key.startswith("group:") and key != group for key in marks):
        return {}

    result = {}
    # Import events have second precision, while marks include microseconds.
    # A changed slot may replace an old mark even after the job was imported.
    marked = _moment(marks.get(group))
    expiry = _moment(deadline)
    if (marked and expiry and marked.replace(microsecond=0) <= imported
            and timedelta(0) < expiry - marked <= timedelta(hours=47)):
        result["telegram"] = marks[group]

    # The old MAX queue kept only a completion mark. Current bindings may
    # have changed, and MAX could succeed even when Telegram did not.
    keys = [key for key in marks if key.startswith("max:")]
    if (len(keys) == 1 and re.fullmatch(r"max:-?[1-9][0-9]{0,18}", keys[0])
            and -(2**63) <= int(keys[0][4:]) < 2**63):
        marked = _moment(marks[keys[0]])
        if marked and marked.replace(microsecond=0) <= imported:
            result["max"] = marks[keys[0]]
    return result

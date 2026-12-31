"""Read-only, on-demand projection of automatic group reminders."""
import asyncio
import hashlib
import logging
import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from . import app
from .reminder_journal import planned_time
from .scheduler import in_reminder_period, is_reminder_event_date
from .service_registry import ServiceRegistry
from .ui import plain_text


PAGE_SIZE = 30


class _Snapshot(ServiceRegistry):
    """Use one consistent read transaction throughout a forecast or preview."""

    def __init__(self, path, db):
        super().__init__(path)
        self.db = db

    def _connection(self, *, notify=True):
        return nullcontext(self.db)

    def ensure_member_contacts(self, service_id, assignments, *, one_off=()):
        # The bot's schedule loader normally syncs missing contacts as it reads.
        # A report must never trigger that maintenance or its change hooks.
        pass


def _occurrences(registry, reminder, start, end, events, covered):
    service_id = reminder["service_id"]
    task = reminder["task"]
    days, clock = reminder["reminder_days"], reminder["reminder_time"]
    # Match the daily job. A shifted assignment may fall on any day, and
    # two consecutive weekly windows may start on the same calendar date.
    first = start.astimezone(timezone.utc)
    run_day = start.date()
    while run_day <= end.astimezone(start.tzinfo).date():
        anchor = run_day + timedelta(days=days)
        local = planned_time(run_day, clock, start.tzinfo)
        run_day += timedelta(days=1)
        planned = local.astimezone(timezone.utc)
        if not first <= planned < end:
            continue
        try:
            window = app._range_reminder_week(registry, service_id, reminder, anchor)
            if window:
                sunday, snapshot = window
                if any(item["names"] for item in app._range_group_assignments(snapshot).values()):
                    yield (anchor, local.date(), sunday), planned, None
                if not task:
                    continue
            if task and task in events.get(anchor, ()):
                _, eligible = app._ordinary_task_sources(registry, service_id, reminder, anchor)
                if eligible:
                    yield (anchor, local.date(), None), planned, None
                continue
            if window or not is_reminder_event_date(anchor, reminder) or not in_reminder_period(anchor, reminder):
                continue
            if not app._covered(SimpleNamespace(service_id=service_id, event_date=anchor), covered):
                yield (anchor, local.date(), None), planned, "Нет утверждённого графика"
            elif not task and events.get(anchor):
                yield (anchor, local.date(), None), planned, None
        except ValueError:
            logging.getLogger(__name__).warning("Не удалось определить даты группового напоминания")
            yield (anchor, local.date(), None), planned, "Проверьте даты задач в графике"


def _cards(registry, service, channel, start, end):
    chats = {"telegram": service["group_chat_id"], "max": service["max_chat_id"]}
    chats = {k: v for k, v in chats.items() if v is not None and (not channel or k == channel)}
    if not service["enabled"] or not chats:
        return
    reminders = [r for r in registry.list_group_reminders(service["id"]) if r["enabled"]]
    if not reminders:
        return
    last = end.astimezone(start.tzinfo).date() + timedelta(days=max(r["reminder_days"] for r in reminders))
    planned_events, covered = app._bot_plan_events(
        registry, start.date(), last, service_id=service["id"],
    )
    events = {}
    for event in planned_events:
        if start.date() <= event.event_date <= last:
            events.setdefault(event.event_date, set()).update(
                row.task for row in event.assignments if row.name and not row.is_informational
            )
    for reminder in reminders:
        ttl = reminder["ttl_hours"]
        if ttl is None:
            ttl = service["group_reminder_ttl_hours"]
        for occurrence, planned, warning in _occurrences(registry, reminder, start, end, events, covered):
            anchor, _, source = occurrence
            day = (source or anchor).isoformat()
            channels = [
                name for name, chat in chats.items()
                if not registry.is_group_reminder_delivered(
                    reminder["id"], day, f"{'group' if name == 'telegram' else 'max'}:{chat}",
                )
            ]
            if not channels:
                continue
            slot = (service["id"], reminder["id"], reminder["task"], day, planned.isoformat(), source)
            key = hashlib.sha256(repr(slot).encode()).hexdigest()[:32]
            yield dict(
                key=key, service=service["name"], task=reminder["task"], event_date=day,
                planned_at=planned.isoformat(), ttl_hours=ttl, channels=channels, warning=warning,
                planned_delete_at=(planned + timedelta(hours=ttl)).isoformat() if ttl else None,
            ), reminder["id"], occurrence


def _preview(registry, reminder_id, occurrence, tz, admin_id, public_url, channels):
    if admin_id is None:
        admin_id = next((uid for uid, is_super in registry.list_admin_ids().items() if is_super), None)
    if not admin_id or not registry.is_super_admin(admin_id):
        return None
    # Keep exception details (including template data) out of the web logs.
    logger = logging.Logger(__name__)
    logger.disabled = True
    result = asyncio.run(app.get_group_reminder_preview(
        reminder_id, SimpleNamespace(admin_tg_id=admin_id, yandex_public_url=public_url),
        registry.path.parent, tz, registry, logger, saved_occurrence=occurrence,
    ))
    data = {"warnings": result["warnings"]} if result.get("warnings") else {}
    if result["has_data"]:
        from .reminder_links import message_fields
        data.update(message_fields(plain_text(result["text"], keep_web=True), "text"))
        if "telegram" in channels and app.visible_units(result["text"]) > app.TELEGRAM_TEXT_LIMIT:
            data["warning"] = "Текст слишком длинный для Telegram. Сократите его перед отправкой."
        return data
    if result.get("empty_text"):
        data["warning"] = "После подстановки полей текст пуст. Бот пропустит отправку."
        return data
    # The renderer sets event_date only after finding a current assignment.
    # Earlier failures mean the occurrence is no longer available.
    if result.get("event_date") and result.get("error") and not result.get("assignment_removed"):
        data["warning"] = plain_text(result["error"])
        return data
    return None


def forecast(path, query, tz, *, now=None, admin_id=None, public_url=""):
    """Run on a worker thread. Preview keys are resolved against a fresh forecast."""
    if set(query) - {"service", "channel", "page", "preview"}:
        raise ValueError
    page = int(query.get("page", 0))
    channel = query.get("channel")
    preview = query.get("preview")
    if (not 0 <= page <= 100000 or channel and channel not in ("telegram", "max")
            or "preview" in query and (len(query) != 1 or not re.fullmatch("[0-9a-f]{32}", preview))):
        raise ValueError
    start = (now or datetime.now(tz)).astimezone(tz)
    end = start.astimezone(timezone.utc) + timedelta(hours=168)
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        registry = _Snapshot(path, db)
        services = []
        cards = []
        for service in sorted(registry.list_services(), key=lambda s: s["name"]):
            services.append({"id": service["id"], "name": service["name"]})
            if query.get("service") and service["id"] != query["service"]:
                continue
            for card, reminder_id, occurrence in _cards(registry, service, channel, start, end):
                if preview:
                    if card["key"] == preview and not card["warning"]:
                        return _preview(registry, reminder_id, occurrence, tz, admin_id, public_url, card["channels"])
                else:
                    cards.append(card)
        if preview:
            return None
    cards.sort(key=lambda c: (c["planned_at"], c["service"], c["key"]))
    offset = page * PAGE_SIZE
    return dict(services=services, cards=cards[offset:offset + PAGE_SIZE],
                total=len(cards), page_size=PAGE_SIZE, timezone=str(tz))

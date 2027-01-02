"""Local reading-plan receipts. Never query external services from the status view."""
import asyncio
import logging
import secrets
from datetime import datetime, timedelta

import aiohttp
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat, TelegramNetworkError, TelegramRetryAfter,
)

from ..max_api import AttachmentNotReady, MaxAPIError, MaxHTTPError
from .reading import ReadingImageError
from .recipient import RecipientError

CHANNELS = {"tg": "Telegram", "max": "MAX"}
DAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
LABELS = {
    "scheduled": "Запланировано", "preparing": "Подготовка файлов",
    "checked": "Файлы проверены", "waiting": "Ожидает отправки", "sending": "Отправляется",
    "sent": "Успешно отправлено", "failed": "Ошибка до отправки",
    "rejected": "Публикация отклонена площадкой", "pending": "Результат отправки неизвестен",
    "partial": "Частично отправлено", "blocked": "Выпуск заблокирован",
}
LOG = logging.getLogger("reminder_bot.debug.reading")


def stamp(now):
    return now.strftime("%d.%m.%Y · %H:%M:%S мск")


def schedule_label(due):
    return DAYS[due.weekday()] + due.strftime(", %d.%m.%Y · %H:%M мск")


def week_key(now):
    return (now.date() + timedelta(days=7-now.weekday())).isoformat()


def targets(config):
    return [d for d in CHANNELS if config[d]]


def run_for(state, key):
    return state.setdefault("runs", {}).setdefault(key, {})


def record(state, now, key, dest, event, **info):
    entry = dict(time=stamp(now), week=key, channel=CHANNELS.get(dest, "Яндекс Диск"),
                 recipient=state["config"].get(dest, ""), event=event, **info)
    state["history"] = [entry, *state.get("history", [])][:60]
    state["status"] = f'{key} · {entry["channel"]} · {event}'
    if event == LABELS["sent"]:
        state["lastSuccess"] = state["status"] + " · " + entry["time"]


def failure(exc, stage, sending):
    """Classify a failure without serializing an exception or request URL."""
    cause = exc.__cause__ or exc
    code = getattr(exc, "code", None) or getattr(exc, "status", None) or getattr(cause, "status", None)
    if type(code) is not int:
        code = None
    status = "pending" if sending else "failed"
    temporary = not sending and isinstance(cause, (OSError, aiohttp.ClientError, asyncio.TimeoutError, TelegramNetworkError, MaxAPIError))
    delay = 0
    reason = "Проверьте подключение и повторите попытку."
    if isinstance(exc, TelegramRetryAfter):
        code, delay, temporary = 429, max(1, exc.retry_after), True
        reason = f"Telegram ограничил запросы. Повторите через {delay} с."
        if sending:
            status = "rejected"
    elif isinstance(exc, (TelegramBadRequest, TelegramForbiddenError, TelegramMigrateToChat)):
        code = 403 if isinstance(exc, TelegramForbiddenError) else 400
        reason = "Проверьте канал, права бота и формат альбома."
        if sending:
            status = "rejected"
    elif isinstance(exc, MaxHTTPError):
        temporary = code == 429 or (not sending and code >= 500)
        if sending and 400 <= code < 500 and code != 408:
            status = "rejected"
        reason = f"MAX вернул HTTP {code}. Проверьте канал и доступ бота."
    elif isinstance(exc, AttachmentNotReady):
        status, temporary = "rejected", True
        reason = "MAX ещё обрабатывает файлы. Повторите позже."
    elif isinstance(exc, PermissionError):
        temporary = False
        reason = "Проверьте права администратора служения и доступ к каналу."
    elif isinstance(exc, (ReadingImageError, RecipientError)):
        reason = str(exc)
        if isinstance(cause, TelegramRetryAfter):
            code, delay, temporary = 429, max(1, cause.retry_after), True
        elif isinstance(cause, (TelegramForbiddenError, TelegramBadRequest)):
            code = 403 if isinstance(cause, TelegramForbiddenError) else 400
    elif not sending and stage == "Настройки и расписание":
        reason = "Проверьте настройки, год папки и расписание."
    if status == "pending":
        reason = "Подтверждения нет. Сверьте канал перед повтором."
    return status, reason, temporary, delay, code


def cooldown(state, dest, detail):
    # Telegram may carry a RetryAfter across the Moscow week boundary.
    until = state.get("telegramLimit") if dest == "tg" else None
    until = until or detail.get("limited")
    return datetime.fromisoformat(until) if until else None


def snapshot(state, now, busy):
    c = state["config"]
    key = week_key(now)
    slot = state.get("sent", {}).get(key, {})
    run = state.get("runs", {}).get(key, {})
    rows = []
    for dest in targets(c):
        detail = run.get(dest, {})
        value = slot.get(dest) or ("blocked" if slot.get("blocked") else
                                   "scheduled" if c["enabled"] else "waiting")
        count = 3 if value == "sent" else detail.get("confirmed", 0)
        if busy and run.get("active") == dest:
            value = run.get("phase", "waiting")
        until = cooldown(state, dest, detail)
        limited = until and now < until
        conflict = ((value == "pending" or count) and value != "sent" and
                    (detail.get("recipient", c[dest]) != c[dest] or
                     detail.get("photos", c["photos"]) != c["photos"]))
        reason = detail.get("reason", "")
        if conflict:
            reason = "Восстановите прежнего получателя и формат для завершения отправки."
        elif limited:
            reason = "Лимит запросов до " + stamp(until)
        elif value == "pending" and not reason:
            reason = "Сначала проверьте, что уже есть в канале."
        elif value == "sent" and detail.get("recipient", c[dest]) != c[dest]:
            reason = "Выпуск доставлен в прежний канал. Новый адрес действует со следующей недели."
        rows.append(dict(dest=dest, channel=CHANNELS[dest], recipient=detail.get("recipient", c[dest]) if value in ("sent", "pending") or count else c[dest],
                         state=value, label=LABELS[value], time=detail.get("time", ""),
                         reason=reason, confirmed=count, locked=bool(conflict or limited),
                         retryAt=schedule_label(datetime.fromisoformat(detail["retryAt"]))
                         if detail.get("retryAt") and datetime.fromisoformat(detail["retryAt"]) > now
                         and c["enabled"] and now.weekday() == c["day"] else ""))
    states = {row["state"] for row in rows}
    phase = run.get("phase") if busy else None
    if not phase:
        if states == {"sent"}:
            phase = "sent"
        elif "sent" in states or any(r["confirmed"] for r in rows):
            phase = "partial"
        else:
            phase = next((s for s in ("pending", "blocked", "rejected", "failed") if s in states),
                         "scheduled" if c["enabled"] else "waiting")
    available = [r for r in rows if r["state"] not in ("sent", "pending") and not r["locked"]]
    action = None
    if available and not busy:
        action = "reading-retry" if any(r["state"] in ("failed", "blocked", "rejected") for r in available) else "reading-send"
    return dict(week=key, serial=run.get("serial", 0), busy=busy, phase=LABELS[phase], rows=rows,
                action=action, files=run.get("files", {}), last=state.get("lastSuccess", ""),
                history=state.get("history", []), attempt=run.get("attemptTime", ""))


def diagnose(state, now, key, dest, exc, stage, sending, detail, attempt, *, reading_error):
    if isinstance(exc, reading_error):
        status, reason, temporary, delay, code = "failed", str(exc), exc.temporary, 0, exc.code
        stage = exc.stage
    else:
        status, reason, temporary, delay, code = failure(exc, stage, sending)
    if stage == "Проверка получателя" and isinstance(exc, RecipientError) and "бот" in reason.lower():
        stage = "Права бота"
    if status == "pending":
        stage = "Подтверждение доставки"
    if isinstance(exc, MaxHTTPError) and code == 403:
        stage = "Права бота"
    diagnostic = secrets.token_hex(5)
    kind = type(exc.__cause__ or exc).__name__
    if delay:
        detail["limited"] = (now + timedelta(seconds=delay)).isoformat()
        if dest == "tg":
            state["telegramLimit"] = detail["limited"]
    detail.update(reason=f"{stage}. {reason} Код {diagnostic}.", time=stamp(now))
    if detail.get("confirmed"):
        detail["reason"] += f' Подтверждено {detail["confirmed"]} из 3.'
    record(state, now, key, dest, detail["reason"], stage=stage, error=kind,
           http=code, attempt=attempt, diagnostic=diagnostic)
    LOG.error("План чтения %s · %s · %s · %s · %s · HTTP %s · попытка %s · %s",
              stamp(now), key, dest, stage, kind, code, attempt, diagnostic)
    return status, temporary, delay

"""Замена ответственного (этап 3.3).

«🚫 Не смогу» в личном напоминании сохраняет запрос для ручной замены
и сообщает только админам. Ранее запущенные групповые опросы продолжают
обрабатываться. Замена действует на одну дату и главнее графика.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta, timezone

from aiogram.exceptions import TelegramBadRequest

from .admin_report import refresh_admin_reports, report_recipients
from .group_send import send_to_service_group
from .personal_delivery import personal_accounts
from .presentation import apply_replacements, is_replaced  # noqa: F401
from .service_registry import (
    NO_REPLACEMENT_PREVIEW, MaxScheduleNeedsRepublish, StaleReplacementRequest, StaleTogetherConfirmation,
)
from .ui import plain_text, screen_text_chunks, send_telegram_screen, user_link, visible_units

POLL_COLLECT = timedelta(hours=12)
# Ответы собираются не позже чем за 12 часов до начала дня события.
POLL_EVENT_MARGIN = timedelta(hours=12)
# Если до этого рубежа уже меньше часа — короткий срок.
POLL_SHORT = timedelta(hours=1)
POLL_OPTIONS = ("Могу", "Не смогу")

# Один поиск замены на (служение, дату, задачу, человека): между проверкой
# «запрос уже есть» и его записью идут отправки в Telegram.
_search_locks: dict[tuple[str, str, str, str], asyncio.Lock] = {}

ScheduleClose = Callable[[str, datetime], None]


def poll_deadline(now: datetime, event_date: date, tz) -> datetime:
    """Срок опроса: 12 часов, но не позже чем за 12 часов до дня события;
    если так выходит меньше часа — один час."""
    # Арифметика в UTC: переход на летнее время не сдвигает срок.
    now_utc = now.astimezone(timezone.utc)
    event_start = datetime.combine(
        event_date, time.min, tzinfo=tz
    ).astimezone(timezone.utc)
    deadline = min(now_utc + POLL_COLLECT, event_start - POLL_EVENT_MARGIN)
    return max(deadline, now_utc + POLL_SHORT).astimezone(tz)


def person_label(name: str, username: str | None) -> str:
    return f"{name} (@{username})" if username else name


def _local(deadline: str | datetime, tz) -> str:
    moment = (
        datetime.fromisoformat(deadline) if isinstance(deadline, str)
        else deadline
    )
    return f"{moment.astimezone(tz):%d.%m %H:%M}"


async def _notify(bot, chat_ids, text: str, logger: logging.Logger) -> list:
    """Отправляет сообщение; возвращает чаты, куда доставить не удалось."""
    failed = []
    for chat_id in chat_ids:
        try:
            await bot.send_message(chat_id, text, parse_mode=None)
        except Exception:  # noqa: BLE001
            failed.append(chat_id)
            logger.warning(
                "Не удалось отправить сообщение о замене в чат %s",
                chat_id, exc_info=True,
            )
    return failed


async def start_replacement_search(
    bot,
    registry,
    service_id: str,
    event_date: date,
    task: str,
    old_name: str,
    old_telegram_id: int | None,
    *,
    admin_actor_id: int,
    tz,
    logger: logging.Logger,
    schedule_close: ScheduleClose | None,
    now: datetime | None = None,
    notify_group: bool = True,
) -> dict | None:
    """Объявление и опрос в чате служения; админам — как назначить самому.

    Запрос замены сохраняется всегда: без опроса (нет чата, опрос не
    отправился, либо notify_group=False) он сразу ждёт /change.
    Возвращает запрос или None (уже есть невыполненный запрос на это)."""
    key = (service_id, event_date.isoformat(), task, old_name)
    # Блокировки прошедших дат больше не нужны; текущие не удаляются, чтобы
    # ожидающий вызов и новый не получили разные блокировки.
    today = datetime.now(tz).date().isoformat()
    for stale in [item for item in _search_locks if item[1] < today]:
        if not _search_locks[stale].locked():
            del _search_locks[stale]
    lock = _search_locks.setdefault(key, asyncio.Lock())
    async with lock:
        return await _start_replacement_search_locked(
            bot, registry, service_id, event_date, task, old_name,
            old_telegram_id, admin_actor_id=admin_actor_id, tz=tz,
            logger=logger, schedule_close=schedule_close, now=now,
            notify_group=notify_group,
        )


async def _start_replacement_search_locked(
    bot,
    registry,
    service_id: str,
    event_date: date,
    task: str,
    old_name: str,
    old_telegram_id: int | None,
    *,
    admin_actor_id: int,
    tz,
    logger: logging.Logger,
    schedule_close: ScheduleClose | None,
    now: datetime | None = None,
    notify_group: bool = True,
) -> dict | None:
    service = registry.get_service(service_id)
    if service is None:
        return None
    event_iso = event_date.isoformat()
    started_at = datetime.now(timezone.utc).isoformat()
    if registry.find_active_replacement_request(
        service_id, event_iso, task, old_name
    ) or is_replaced(
        registry.list_replacements(service_id, event_iso), task, old_name
    ):
        return None
    admins = report_recipients(registry, service_id, admin_actor_id)
    date_text = f"{event_date:%d.%m.%Y}"
    manual = f"Назначить самому: /change {task} @username"
    now = now or datetime.now(timezone.utc)
    deadline = poll_deadline(now.astimezone(tz), event_date, tz)

    async def manual_request(reason: str) -> dict | None:
        request_id = f"manual-{secrets.token_hex(8)}"
        registry.create_replacement_poll(
            request_id, service_id, event_iso, task, old_name,
            old_telegram_id, 0, 0, None,
            deadline.astimezone(timezone.utc).isoformat(), status="closed",
            started_at=started_at,
        )
        await _notify(
            bot, admins,
            f"⚠️ Нужна замена: «{task}» · {service['name']} · {date_text} "
            f"вместо {old_name}. {reason}\n{manual}",
            logger,
        )
        return registry.get_replacement_poll(request_id)

    if not notify_group:
        return await manual_request(
            "Назначьте замену вручную; ответ участника не публикуется в чате."
        )
    chat_id = service.get("group_chat_id")
    if not chat_id or not service.get("enabled", True):
        return await manual_request(
            "Чат служения не привязан — опрос не запущен."
        )
    try:
        notice_text = (
            f"🚫 {user_link(old_telegram_id, old_name)} не сможет участвовать "
            f"в задаче «{task}» {date_text}. Нужна замена — ответьте в опросе до "
            f"{_local(deadline, tz)}."
        )
        notice = await send_to_service_group(
            lambda target, text, **kwargs: send_telegram_screen(
                bot.send_message, target, text, limit=4096, **kwargs,
            ),
            chat_id, notice_text, service, registry=registry, logger=logger,
        )
        poll_message = await send_to_service_group(
            bot.send_poll, chat_id,
            f"Кто сможет участвовать в задаче «{task}» {date_text}?"[:300],
            service, registry=registry, logger=logger,
            options=list(POLL_OPTIONS), is_anonymous=False,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось запустить опрос замены")
        return await manual_request(
            "Опрос в чате служения отправить не удалось."
        )
    poll_id = poll_message.poll.id
    try:
        registry.create_replacement_poll(
            poll_id, service_id, event_iso, task, old_name, old_telegram_id,
            chat_id, poll_message.message_id,
            getattr(notice, "message_id", None),
            deadline.astimezone(timezone.utc).isoformat(),
            started_at=started_at,
        )
    except Exception:  # noqa: BLE001
        # Опрос без записи нельзя подсчитать — останавливаем его.
        logger.exception("Не удалось сохранить опрос замены %s", poll_id)
        stopped = True
        try:
            await bot.stop_poll(chat_id, poll_message.message_id)
        except Exception:  # noqa: BLE001
            stopped = False
            logger.warning(
                "Не удалось остановить опрос замены %s", poll_id,
                exc_info=True,
            )
        state = (
            "Опрос в чате остановлен." if stopped else
            "Опрос в чате остановить не удалось — остановите его вручную, "
            "голоса в нём не учитываются."
        )
        await _notify(
            bot, admins,
            f"⚠️ Поиск замены не запущен из-за ошибки: «{task}» · "
            f"{service['name']} · {date_text} вместо {old_name}. "
            f"{state}\n{manual}",
            logger,
        )
        return None
    timer_note = ""
    if schedule_close is not None:
        try:
            schedule_close(poll_id, deadline)
        except Exception:  # noqa: BLE001
            # Опрос и запись остаются открытыми: при запуске бот снова
            # ставит открытые опросы на таймер итога, /change работает всегда.
            logger.exception("Не удалось поставить таймер опроса %s", poll_id)
            timer_note = (
                "\n⚠️ Таймер итога не поставлен: итог подведётся после "
                "перезапуска бота, или назначьте замену сами."
            )
    await _notify(
        bot, admins,
        f"🔎 Ищем замену: «{task}» · {service['name']} · {date_text} вместо "
        f"{old_name}. Опрос в чате служения до {_local(deadline, tz)}.\n"
        f"{manual}{timer_note}",
        logger,
    )
    return registry.get_replacement_poll(poll_id)


def choose_volunteer(registry, poll: dict) -> dict | None:
    """Первый «Могу» из людей с этой задачей, иначе первый «Могу»."""
    volunteers = [
        answer for answer in registry.list_poll_answers(poll["poll_id"])
        if answer["can"] and answer["telegram_id"] != poll["old_telegram_id"]
        and substitute_from_answer(registry, poll, answer)["name"]
        != poll["old_name"]
    ]
    volunteers = [
        answer for answer in volunteers
        if not registry.replacement_assignment_errors(
            poll["service_id"], poll["event_date"], poll["task"], poll["old_name"],
            substitute_from_answer(registry, poll, answer)["name"],
            telegram_id=answer["telegram_id"],
        )
    ]
    if not volunteers:
        return None
    task_people = registry.task_member_ids(poll["service_id"], poll["task"])
    return next(
        (item for item in volunteers if item["telegram_id"] in task_people),
        volunteers[0],
    )


def substitute_from_answer(registry, poll: dict, answer: dict) -> dict:
    person = registry.service_person(
        poll["service_id"], answer["telegram_id"], poll["task"]
    )
    name = (
        person["name"] if person
        else answer["full_name"] or (
            f"@{answer['username']}" if answer["username"]
            else "Участник чата"
        )
    )
    return {
        "name": name,
        "telegram_id": answer["telegram_id"],
        "username": (person or {}).get("username") or answer["username"],
    }


async def finish_replacement(
    bot,
    registry,
    poll: dict,
    substitute: dict | None,
    *,
    source: str,
    actor_id: int | None,
    admin_actor_id: int,
    tz,
    logger: logging.Logger,
    report_limit: int,
    expected_together: dict | None = None,
    expected_approvals: dict | None = None,
    old_telegram_id=NO_REPLACEMENT_PREVIEW,
) -> bool:
    """Закрывает опрос и назначает замену (substitute=None — по ответам).

    Опрос без подходящего «Могу» закрывается, а запрос ждёт /change.
    False — итог по сроку уже подведён или замену уже назначили."""
    if expected_together is not None:
        registry.check_together_revision(poll["service_id"], expected_together)
    guarded = (expected_approvals is not None or expected_together is not None
               or old_telegram_id is not NO_REPLACEMENT_PREVIEW)
    # A rejected manual confirmation must leave the original poll usable.
    current_poll = registry.get_replacement_poll(poll["poll_id"]) if guarded else None
    was_open = (bool(current_poll and current_poll["status"] == "open")
                if guarded else registry.close_replacement_poll(poll["poll_id"]))
    if not was_open and substitute is None:
        return False
    async def stop_poll():
        try:
            await stop_pending_replacement_poll(bot, registry, poll["poll_id"], logger)
        except Exception:
            # The close/claim and its stop journal already committed. A failed
            # cleanup acknowledgement must not report the assignment as failed.
            logger.warning("Остановка опроса замены остаётся для повторной проверки", exc_info=True)

    async def committed_stop():
        # The request is already committed. Finish the bounded stop even if
        # shutdown cancels this update; the dispatcher drains the handler.
        task = asyncio.create_task(stop_poll())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    if not guarded:
        await stop_poll()
    service = registry.get_service(poll["service_id"])
    if service is None:
        return True
    event_date = date.fromisoformat(poll["event_date"])
    date_text = f"{event_date:%d.%m.%Y}"
    admins = report_recipients(registry, service["id"], admin_actor_id)

    async def retire_stale_request():
        notices = [
            _notice(service["id"], recipient,
                    f"⚠️ Запрос замены «{poll['task']}» · {service['name']} · "
                    f"{date_text} устарел после утверждения графика. Проверьте "
                    "назначение и при необходимости начните поиск замены заново.",
                    "админы", poll=poll if guarded else None)
            for recipient in dict.fromkeys([*admins, *([actor_id] if actor_id else [])])
        ]
        if registry.claim_replacement_request(poll["poll_id"], notices=notices):
            if guarded:
                await committed_stop()
            await deliver_replacement_notices(bot, registry, logger,
                                              ids=[notice["id"] for notice in notices], stop_polls=False)

    try:
        registry.validate_replacement_request(poll)
    except StaleReplacementRequest:
        await retire_stale_request()
        return False
    if substitute is None:
        answer = choose_volunteer(registry, poll)
        substitute = (
            substitute_from_answer(registry, poll, answer) if answer else None
        )
    if substitute is None:
        await _notify(
            bot, admins,
            f"⚠️ Замена не найдена: «{poll['task']}» · {service['name']} · "
            f"{date_text} вместо {poll['old_name']} — нет подходящего участника "
            f"среди ответивших «Могу». Проверьте допуск и обязанности внутри смены."
            f"\nНазначьте сами: /change {poll['task']} @username",
            logger,
        )
        return True
    if not guarded and not registry.claim_replacement_request(poll["poll_id"]):
        return False
    try:
        assigned = await assign_replacement(
            bot, registry, service, event_date, poll["task"], poll["old_name"],
            substitute, source=source, actor_id=actor_id,
            admin_actor_id=admin_actor_id, logger=logger,
            report_limit=report_limit, request_id=poll["poll_id"],
            old_telegram_id=old_telegram_id,
            **({"expected_together": expected_together, "expected_approvals": expected_approvals,
                "claim_request": True,
                "on_committed": committed_stop} if guarded else {}),
        )
        if not assigned:
            return False
    except StaleReplacementRequest:
        await retire_stale_request()
        return False
    except StaleTogetherConfirmation:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось назначить замену по опросу %s", poll["poll_id"])
        try:
            if not guarded:
                registry.release_replacement_request(poll["poll_id"])
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось вернуть запрос замены %s", poll["poll_id"])
        await _notify(
            bot, admins,
            f"⚠️ Не удалось назначить замену: «{poll['task']}» · "
            f"{service['name']} · {date_text} вместо {poll['old_name']}.\n"
            f"Назначьте сами: /change {poll['task']} @username",
            logger,
        )
        raise
    return True


async def assign_replacement(
    bot,
    registry,
    service: dict,
    event_date: date,
    task: str,
    old_name: str,
    substitute: dict,
    *,
    source: str,
    actor_id: int | None,
    admin_actor_id: int,
    logger: logging.Logger,
    report_limit: int,
    expect_current: bool = False,
    request_id: str | None = None,
    expected_together: dict | None = None,
    expected_approvals: dict | None = None,
    claim_request: bool = False,
    on_committed: Callable[[], Awaitable[None]] | None = None,
    old_telegram_id=NO_REPLACEMENT_PREVIEW,
) -> bool:
    """Сохраняет замену и сообщает о ней чату, админам и заменяющему.

    Исключение — только если не удалось сохранить саму замену; сбои
    уведомлений после сохранения записываются в журнал. False — с
    expect_current человека уже заменили (экран устарел)."""
    event_iso = event_date.isoformat()
    max_errors: list[Exception] = []
    max_messages: list[int] = []
    notices = _replacement_notices(registry, service, event_date, task, old_name, substitute,
                                   source=source, admin_actor_id=admin_actor_id, report_limit=report_limit)
    if on_committed is not None and request_id is not None:
        poll = registry.get_replacement_poll(request_id)
        if poll and poll.get("message_id"):
            for notice in notices:
                notice["poll"] = {"poll_id": poll["poll_id"], "chat_id": poll["chat_id"], "message_id": poll["message_id"]}
    if not registry.set_replacement(
        service["id"], event_iso, task, old_name, substitute["name"],
        substitute.get("telegram_id"), substitute.get("username") or "",
        source, actor_id, expect_current=expect_current, request_id=request_id,
        on_max_error=max_errors.append, on_max_queued=max_messages.append,
        confirm_substitute=True, notices=notices, old_telegram_id=old_telegram_id,
        **({"expected_together": expected_together} if expected_together is not None else {}),
        **({"expected_approvals": expected_approvals} if expected_approvals is not None else {}),
        **({"claim_request": True} if claim_request else {}),
    ):
        return False
    if on_committed is not None:
        await on_committed()
    try:
        failed = await _announce_replacement(
            bot, registry, service, event_date, task, old_name, substitute,
            source=source, admin_actor_id=admin_actor_id, logger=logger,
            report_limit=report_limit, notice_ids=[notice["id"] for notice in notices],
        )
    except Exception:  # noqa: BLE001
        logger.exception("Замена сохранена, но оповещение о ней не завершено")
        failed = ["оповещение прервано"]
    await _finish_delivery(
        bot, registry, service, actor_id, admin_actor_id, logger, failed, max_errors, max_messages,
        f"Замена «{task}» {event_date:%d.%m.%Y} ({substitute['name']} вместо {old_name}) сохранена",
    )
    return True


async def assign_replacement_batch(
    bot, registry, service, changes, *, actor_id, admin_actor_id, logger, report_limit,
    expected_together, cancel_replacement_close=None, require_active=False, expected_editor=None,
    expected_approvals=None,
) -> bool:
    """Commit first, then announce the exchange once, including all changed dates."""
    service_id = service["id"]
    by_day = {}
    individual = []
    for change in changes:
        day, task, old = change["event_date"], change["task"], change["old_name"]
        substitute = change["substitute"]
        old_id = change.get("old_telegram_id")
        if "old_telegram_id" not in change:
            old_id = (registry.get_responsible_contact(service_id, task, old) or {}).get("telegram_id")
        by_day.setdefault(day, []).append(
            f"{task}: {user_link(substitute.get('telegram_id'), substitute['name'])} "
            f"вместо {user_link(old_id, old)}"
        )
        individual.append(_individual_notices(service, day, task, old, substitute, report_limit))
    lines = ["✅ Замены в графике"]
    for day, entries in by_day.items():
        lines.extend(["", f"{day:%d.%m.%Y}", *entries])
    summary = "\n".join(lines)
    if visible_units(summary) > 4096:
        raise ValueError("Сообщение о заменах слишком длинное. Уточните названия задач и участников.")
    notices = []
    if service.get("group_chat_id") and service.get("enabled", True):
        notices.append(_notice(service_id, service["group_chat_id"], summary, "чат служения",
                               group=True, thread_id=service.get("group_thread_id")))
    admin_parts = screen_text_chunks(f"{service['name']}\n{plain_text(summary)}", limit=4096)
    for recipient in report_recipients(registry, service_id, admin_actor_id):
        notices.extend(_notice(service_id, recipient, part, "админы") for part in admin_parts)
    max_errors, max_messages = [], []
    try:
        polls = registry.set_replacement_batch(
            service_id, changes, actor_id=actor_id, expected_together=expected_together,
            notices=notices, individual_notices=individual, require_active=require_active,
            expected_editor=expected_editor, expected_approvals=expected_approvals,
            on_max_error=max_errors.append, on_max_queued=max_messages.append,
        )
    except StaleReplacementRequest:
        return False
    if polls is None:
        raise ValueError(
            "После утверждения графика прежний запрос на замену устарел и был закрыт. "
            "Проверьте назначения и подтвердите замену заново."
        )
    for poll_id in polls:
        try:
            if cancel_replacement_close:
                cancel_replacement_close(poll_id)
            await stop_pending_replacement_poll(bot, registry, poll_id, logger)
        except Exception:
            logger.exception("Не удалось завершить опрос после замены")
    try:
        ids = [notice["id"] for notice in notices]
        ids.extend(notice["id"] for group in individual for notice in group)
        failed = await deliver_replacement_notices(bot, registry, logger, ids=ids, stop_polls=False)
    except Exception:
        logger.exception("Замены сохранены, но оповещение о них не завершено")
        failed = ["оповещение прервано"]
    await _finish_delivery(
        bot, registry, service, actor_id, admin_actor_id, logger, failed, max_errors, max_messages,
        f"Замены в графике «{service['name']}» сохранены",
    )
    return True


async def _finish_delivery(
    bot, registry, service, actor_id, admin_actor_id, logger, failed, max_errors, max_messages, result,
):
    if service.get("max_chat_id"):
        try:
            if any(isinstance(exc, MaxScheduleNeedsRepublish) for exc in max_errors):
                failed.append("MAX — опубликуйте актуальный график вручную")
            elif max_errors:
                logger.error("Не удалось подготовить график с заменой для MAX", exc_info=max_errors[0])
                failed.append("MAX")
            elif max_messages:
                client = registry.max_client
                if client is not None:
                    await client.deliver(registry, logger, service_id=service["id"])
                if not all(registry.max_message_delivered(message_id) for message_id in max_messages):
                    failed.append("MAX")
        except Exception:
            logger.exception("Не удалось обработать доставку замены в MAX")
            failed.append("MAX")
    if failed:
        try:
            # Предупреждение — и админам служения, и тому, кто назначил.
            recipients = list(dict.fromkeys(
                item for item in (
                    *report_recipients(registry, service["id"], admin_actor_id),
                    actor_id,
                ) if item
            ))
            await _notify(
                bot, recipients,
                f"⚠️ {result}, но сообщение не дошло: "
                f"{', '.join(failed)}. Предупредите их сами.",
                logger,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось сообщить о сбое оповещения замены")


def _notice(service_id, chat_id, text, label, *, group=False, thread_id=None, poll=None,
            recipient_role="admin"):
    return {"id": secrets.token_urlsafe(18), "service_id": service_id,
            "chat_id": chat_id, "text": text, "label": label,
            "group": group, "thread_id": thread_id,
            "recipient_role": "group" if group else recipient_role,
            "poll": ({"poll_id": poll["poll_id"], "chat_id": poll["chat_id"], "message_id": poll["message_id"]}
                     if poll and poll.get("message_id") else None)}


def _replacement_notices(registry, service, event_date, task, old_name, substitute,
                         *, source, admin_actor_id, report_limit=4096):
    date_text = f"{event_date:%d.%m.%Y}"
    old_contact = registry.get_responsible_contact(
        service["id"], task, old_name,
    )
    group_text = (
        f"✅ Замена: «{task}» {date_text} — "
        f"{user_link(substitute.get('telegram_id'), substitute['name'])} "
        f"вместо {user_link((old_contact or {}).get('telegram_id'), old_name)}."
    )
    admin_text = (
        f"✅ Замена: «{task}» {date_text} — "
        f"{person_label(substitute['name'], substitute.get('username'))} "
        f"вместо {old_name}."
    )
    how = "по опросу" if source == "poll" else "назначил админ"
    notices = []
    if service.get("group_chat_id") and service.get("enabled", True):
        notices.append(_notice(service["id"], service["group_chat_id"], group_text,
                               "чат служения", group=True, thread_id=service.get("group_thread_id")))
    for recipient in report_recipients(registry, service["id"], admin_actor_id):
        notices.append(_notice(service["id"], recipient,
                               f"{admin_text} ({service['name']}, {how})", "админы"))
    notices.extend(_individual_notices(service, event_date, task, old_name, substitute, report_limit))
    return notices


def _individual_notices(service, event_date, task, old_name, substitute, report_limit):
    date_text = f"{event_date:%d.%m.%Y}"
    notices = []
    if substitute.get("telegram_id"):
        notices.append(_notice(service["id"], substitute["telegram_id"],
                               f"✅ Вы назначены: «{task}» · {service['name']} · {date_text} "
                               f"вместо {old_name}. Спасибо!", "заменяющий", recipient_role="substitute"))
    notices.append({**_notice(service["id"], 0, "", "отчёт админам", recipient_role="report_refresh"),
                    "report": {"event_date": event_date.isoformat(), "task": task, "limit": report_limit}})
    return notices


async def stop_pending_replacement_poll(bot, registry, poll_id, logger, *, due_only=False):
    rows = registry.pending_replacement_poll_stops(poll_id=poll_id, due_only=due_only)
    if not rows:
        return
    pending = rows[0]
    try:
        await asyncio.wait_for(bot.stop_poll(pending["chat_id"], pending["message_id"]), timeout=10)
    except TelegramBadRequest as exc:
        if not any(term in str(exc).lower() for term in ("poll has already been closed", "poll is already closed")):
            registry.defer_replacement_poll_stop(poll_id)
            logger.info("Остановка опроса замены сохранена для повтора", exc_info=True)
            return
    except Exception:
        registry.defer_replacement_poll_stop(poll_id)
        logger.info("Остановка опроса замены сохранена для повтора", exc_info=True)
        return
    registry.complete_replacement_poll_stop(poll_id)


async def retry_replacement_poll_stops(bot, registry, logger):
    deadline = asyncio.get_running_loop().time() + 20
    for pending in registry.pending_replacement_poll_stops(due_only=True):
        if asyncio.get_running_loop().time() >= deadline:
            break
        await stop_pending_replacement_poll(bot, registry, pending["poll_id"], logger, due_only=True)


_active_notices = set()


class _SkipNotice(Exception):
    pass


class _NoticeUnavailable(_SkipNotice):
    pass


def _fresh_notice(registry, notice_id):
    rows = registry.pending_replacement_notices(ids=[notice_id], due_only=True)
    if not rows:
        raise _NoticeUnavailable
    notice = rows[0]
    service = registry.get_service(notice["service_id"])
    if service is None:
        raise _SkipNotice
    role = notice.get("recipient_role") or ("group" if notice["group"] else "admin")
    if role == "report_refresh":
        return notice, service  # Rebuild from current assignments, including later changes.
    if not registry.replacement_notice_current(notice) or any(
        not registry.replacement_notice_current({**notice, "replacement": item})
        for item in notice.get("batch_replacements", ())
    ):
        raise _SkipNotice
    if role == "admin":
        if not (registry.is_super_admin(notice["chat_id"])
                or registry.is_service_admin(notice["chat_id"], notice["service_id"])):
            raise _SkipNotice
    elif role == "substitute":
        if (notice.get("replacement") or {}).get("telegram_id") != notice["chat_id"]:
            raise _SkipNotice
    elif role != "group":
        raise _SkipNotice
    return notice, service


async def deliver_replacement_notices(bot, registry, logger, *, ids=None, stop_polls=True):
    """Retry pending recipients, validating each actual send after every wait.

    Unacknowledged network results are at-least-once; known successes are
    removed synchronously. Poll stops have an independent durable journal.
    """
    failed, stopped = [], set()
    for cached in registry.pending_replacement_notices(ids=ids, due_only=True):
        notice_id = cached["id"]
        key = (str(registry.path.resolve()), notice_id)
        if key in _active_notices:
            continue
        _active_notices.add(key)
        try:
            notice, _service = _fresh_notice(registry, notice_id)
            poll_id = (notice.get("poll") or {}).get("poll_id")
            if poll_id and stop_polls and poll_id not in stopped:
                await stop_pending_replacement_poll(bot, registry, poll_id, logger, due_only=True)
                stopped.add(poll_id)

            async def send_notice():
                # wait_for schedules this coroutine separately. Do not retain
                # authorization or routing read before poll-stop / scheduling.
                fresh, service = _fresh_notice(registry, notice_id)
                if fresh.get("recipient_role") == "report_refresh":
                    admins = registry.list_admin_ids()
                    fallback = next((admin for admin, is_super in admins.items() if is_super), None)
                    if fallback is None:
                        raise RuntimeError("Нет текущего суперадминистратора для обновления отчёта")
                    report = fresh["report"]
                    complete = await refresh_admin_reports(
                        bot, registry, service["id"], date.fromisoformat(report["event_date"]), fallback,
                        logger, report["limit"], task=report["task"],
                        queued_replacement=fresh["replacement"],
                    )
                    if complete is not True:
                        raise RuntimeError("Обновление отчёта админам не завершено")
                    registry.complete_replacement_notice(notice_id)
                    return
                if fresh["group"] and (
                    not service.get("enabled", True)
                    or service.get("group_chat_id") != fresh["chat_id"]
                    or (service.get("group_thread_id") or None) != (fresh["thread_id"] or None)
                ):
                    raise _SkipNotice

                async def checked_send(target, text, **kwargs):
                    latest, current = _fresh_notice(registry, notice_id)
                    if latest.get("recipient_role") == "substitute":
                        accounts = personal_accounts(registry, latest["chat_id"])
                        if not accounts:
                            raise _SkipNotice
                        target = accounts[0]
                    if latest["group"]:
                        if not current.get("enabled", True) or current.get("group_chat_id") != target:
                            raise _SkipNotice
                        actual_thread = kwargs.get("message_thread_id") or None
                        current_thread = current.get("group_thread_id") or None
                        if actual_thread is not None:
                            if current_thread != actual_thread:
                                raise _SkipNotice
                        elif current_thread != (latest["thread_id"] or None):
                            # General-topic fallback is allowed only for the
                            # original closed/deleted topic, never another topic.
                            raise _SkipNotice
                    return await bot.send_message(target, text, **kwargs)

                if fresh["group"]:
                    await send_to_service_group(
                        lambda target, text, **kwargs: send_telegram_screen(
                            checked_send, target, text, limit=4096, **kwargs),
                        fresh["chat_id"], fresh["text"], service, registry=registry, logger=logger,
                    )
                else:
                    await checked_send(fresh["chat_id"], fresh["text"], parse_mode=None)
                # Persist success in this coroutine before wait_for yields the
                # result back to its caller, which can be cancelled meanwhile.
                registry.complete_replacement_notice(notice_id)

            if notice.get("recipient_role") == "report_refresh":
                # Each report edit/send has its own deadline, including retries.
                await send_notice()
            else:
                await asyncio.wait_for(send_notice(), timeout=10)
        except _NoticeUnavailable:
            # A deferred row can become due during this check. Do not delete it.
            pass
        except _SkipNotice:
            registry.complete_replacement_notice(notice_id)
        except Exception:
            failed.append(cached["label"])
            logger.warning("Оповещение замены сохранено для повторной доставки", exc_info=True)
            registry.defer_replacement_notice(notice_id)
        finally:
            _active_notices.discard(key)
    return list(dict.fromkeys(failed))


async def _announce_replacement(
    bot, registry, service, event_date, task, old_name, substitute, *, source,
    admin_actor_id, logger, report_limit, notice_ids,
) -> list[str]:
    return await deliver_replacement_notices(bot, registry, logger, ids=notice_ids, stop_polls=False)


def poll_answer_choice(option_ids) -> bool | None:
    """Вариант опроса: True — «Могу», False — «Не смогу», None — отозван."""
    if not option_ids:
        return None
    return option_ids[0] == 0


CHANGE_USAGE = "Формат: /change {задача} @username [дд.мм]"


def parse_change_args(
    args: str | None, today: date | None = None
) -> tuple[str, str, date | None]:
    """«/change звук @alex 18.10» → ("звук", "alex", date(…, 10, 18)).

    Дата необязательна; без года — ближайшая такая дата не раньше today."""
    parts = (args or "").split()
    at = [index for index, part in enumerate(parts) if part.startswith("@")]
    if not at or at[-1] == 0 or len(parts[at[-1]]) < 2:
        raise ValueError(CHANGE_USAGE)
    index = at[-1]
    rest = parts[index + 1:]
    if len(rest) > 1:
        raise ValueError(CHANGE_USAGE)
    event_date = parse_event_date(rest[0], today) if rest else None
    return " ".join(parts[:index]), parts[index][1:], event_date


def parse_event_date(text: str, today: date | None = None) -> date:
    today = today or date.today()
    pieces = text.strip().split(".")
    try:
        if len(pieces) == 2:
            day, month = int(pieces[0]), int(pieces[1])
            candidate = date(today.year, month, day)
            if candidate < today:
                candidate = date(today.year + 1, month, day)
            return candidate
        if len(pieces) == 3:
            year = int(pieces[2])
            year = year + 2000 if year < 100 else year
            return date(year, int(pieces[1]), int(pieces[0]))
    except ValueError:
        pass
    raise ValueError("Дата — в формате дд.мм или дд.мм.гггг. " + CHANGE_USAGE)
